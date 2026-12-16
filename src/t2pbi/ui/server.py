"""The supervisor UI's local web server (``t2pbi ui``; the owner's decisions, 2026-12-15).

A JSON API over :mod:`t2pbi.ui.runs` (reading run folders) and :mod:`t2pbi.ui.launch` (starting
and controlling runs), a Server-Sent Events stream per run (its view again whenever its folder
changes), and the built React front end (``ui/dist``, see ``ui/README.md``).

It listens on 127.0.0.1 only. It starts processes on this machine, so it answers only requests
addressed to itself (the Host header: a DNS-rebinding page can't read it), and a request that
changes anything must carry the ``X-T2PBI`` header and, if it has an Origin, ours: a web page
elsewhere can't make a browser start or stop a run. It never serves ``.env`` or any file outside
a run's folder and its screenshots.
"""

from __future__ import annotations

import asyncio
import threading
import webbrowser
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from t2pbi.ui import launch
from t2pbi.ui.runs import (
    HandoverView,
    RunReader,
    RunSummary,
    RunView,
    run_folder,
    run_id,
    run_key,
    signature,
)

# The built front end: <repo>/ui/dist (npm ci && npm run build in ui/).
DIST = Path(__file__).resolve().parents[3] / "ui" / "dist"
HEADER = "x-t2pbi"
WORKBOOKS = (".twb", ".twbx")


class StartRequest(BaseModel):
    workbook: str
    screenshots: str | None = None
    budget: float | None = None
    rounds: int | None = None
    refine: bool = True
    packaged_data: bool = False


class ResumeRequest(BaseModel):
    add_budget: float | None = None
    finish: bool = False


class MoreRoundsRequest(BaseModel):
    rounds: int = Field(ge=1, le=20)
    add_budget: float | None = Field(default=None, ge=0)
    problems: list[str] = Field(default_factory=list, max_length=200)  # picked: the rounds work on these only


class OpenRequest(BaseModel):
    what: Literal["project", "folder", "handover", "problems"]  # never a path: the server finds it


def create_app(root: Path, *, port: int = 8765, dist: Path | None = DIST, browse_start: Path | None = None) -> FastAPI:
    root = root.resolve()
    reader = RunReader(root)
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    app = FastAPI(title="t2pbi supervisor", docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.headers.get("host") not in allowed_hosts:
            return JSONResponse({"detail": "Not this server's address."}, status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if request.headers.get(HEADER) != "1" or (origin is not None and origin not in allowed_origins):
                return JSONResponse({"detail": "Refused: not from the t2pbi UI."}, status_code=403)
        return await call_next(request)

    def folder_of(key: str) -> Path:
        try:
            return run_folder(root, key)
        except KeyError:
            raise HTTPException(404, "No such run.") from None

    def fail(exc: Exception) -> HTTPException:
        return HTTPException(409, str(exc))

    # ------------------------------------------------------------------ reading

    @app.get("/api/runs", response_model=list[RunSummary])
    async def runs() -> list[RunSummary]:
        return await run_in_threadpool(reader.summaries)

    @app.get("/api/runs/{key}", response_model=RunView)
    async def run(key: str) -> RunView:
        return await run_in_threadpool(reader.view, folder_of(key))

    @app.get("/api/runs/{key}/stream")
    async def stream(key: str, request: Request) -> StreamingResponse:
        folder = folder_of(key)

        async def events():
            seen = None
            while not await request.is_disconnected():
                now = await run_in_threadpool(signature, folder)
                if now != seen:
                    seen = now
                    view = await run_in_threadpool(reader.view, folder)
                    yield f"event: run\ndata: {view.model_dump_json()}\n\n"
                else:
                    yield ": still here\n\n"
                await asyncio.sleep(1.0)

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/runs/{key}/capture/{page_id}/{round_no}")
    async def capture(key: str, page_id: str, round_no: int) -> FileResponse:
        path = reader.capture(folder_of(key), page_id, round_no)
        if path is None:
            raise HTTPException(404, "No capture for that page and round.")
        return FileResponse(path, media_type="image/png")

    @app.get("/api/runs/{key}/reference/{index}")
    async def reference(key: str, index: int, page: str) -> FileResponse:
        path = await run_in_threadpool(reader.reference, folder_of(key), page, index)
        if path is None:
            raise HTTPException(404, "No such screenshot.")
        return FileResponse(path)

    @app.get("/api/runs/{key}/rounds/{round_no}/diff", response_class=PlainTextResponse)
    async def diff(key: str, round_no: int, full: bool = False) -> str:
        return await run_in_threadpool(reader.diff, folder_of(key), round_no, full)

    @app.get("/api/runs/{key}/handover", response_model=HandoverView)
    async def handover(key: str) -> HandoverView:
        view = await run_in_threadpool(reader.handover, folder_of(key))
        if view is None:
            raise HTTPException(404, "No handover yet: it is written when the run ends.")
        return view

    @app.get("/api/browse")
    async def browse(path: str | None = None) -> dict:
        return await run_in_threadpool(_browse, Path(path) if path else (browse_start or Path.cwd()))

    @app.get("/api/check")
    async def check(workbook: str, screenshots: str | None = None) -> dict:
        return await run_in_threadpool(_check, Path(workbook), Path(screenshots) if screenshots else None)

    # ------------------------------------------------------------------ controls

    @app.post("/api/runs")
    async def start(body: StartRequest) -> dict:
        try:
            folder = await run_in_threadpool(
                lambda: launch.start(root, Path(body.workbook), screenshots=Path(body.screenshots) if body.screenshots else None,
                                     budget=body.budget, rounds=body.rounds, refine=body.refine,
                                     packaged_data=body.packaged_data))
        except launch.LaunchError as exc:
            raise fail(exc) from exc
        return {"key": run_key(run_id(root, folder))}

    @app.post("/api/runs/{key}/pause")
    async def pause(key: str) -> dict:
        try:
            launch.pause(folder_of(key))
        except launch.LaunchError as exc:
            raise fail(exc) from exc
        return {"ok": True}

    @app.post("/api/runs/{key}/cancel-pause")
    async def cancel_pause(key: str) -> dict:
        launch.cancel_pause(folder_of(key))
        return {"ok": True}

    @app.post("/api/runs/{key}/stop")
    async def stop(key: str) -> dict:
        try:
            launch.stop(folder_of(key))
        except launch.LaunchError as exc:
            raise fail(exc) from exc
        return {"ok": True}

    @app.post("/api/runs/{key}/resume")
    async def resume(key: str, body: ResumeRequest) -> dict:
        try:
            await run_in_threadpool(launch.resume, folder_of(key), add_budget=body.add_budget, finish=body.finish)
        except launch.LaunchError as exc:
            raise fail(exc) from exc
        return {"ok": True}

    @app.post("/api/runs/{key}/more-rounds")
    async def more_rounds(key: str, body: MoreRoundsRequest) -> dict:
        try:
            await run_in_threadpool(launch.more_rounds, folder_of(key), body.rounds, add_budget=body.add_budget,
                                    problems=body.problems)
        except launch.LaunchError as exc:
            raise fail(exc) from exc
        return {"ok": True}

    @app.post("/api/runs/{key}/open-copy")
    async def open_copy(key: str) -> dict:
        try:
            copy = await run_in_threadpool(launch.open_copy, folder_of(key))
        except launch.LaunchError as exc:
            raise fail(exc) from exc
        return {"copy": str(copy)}

    @app.post("/api/runs/{key}/open")
    async def open_item(key: str, body: OpenRequest) -> dict:
        folder = folder_of(key)

        def opened() -> Path:
            finished = reader.summary(folder).status == "finished"
            return launch.open_item(folder, body.what, finished=finished)

        try:
            path = await run_in_threadpool(opened)
        except launch.LaunchError as exc:
            raise fail(exc) from exc
        return {"path": str(path)}

    # ------------------------------------------------------------------ the front end

    if dist is not None and (dist / "index.html").is_file():
        app.mount("/", StaticFiles(directory=dist, html=True), name="front-end")
    else:
        @app.get("/", response_class=PlainTextResponse)
        async def not_built() -> str:
            return ("The UI's front end isn't built. In the repository's ui/ folder run:\n"
                    "  npm ci\n  npm run build\nthen restart t2pbi ui.")

    return app


def _browse(path: Path) -> dict:
    """A folder's subfolders and workbooks, for the New migration form's picker."""

    path = path.expanduser().resolve()
    if path.is_file():
        path = path.parent
    if not path.is_dir():
        raise HTTPException(404, f"No such folder: {path}")
    entries = []
    try:
        children = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError as exc:
        raise HTTPException(403, str(exc)) from exc
    for child in children:
        if child.name.startswith("."):
            continue
        if child.is_dir():
            entries.append({"name": child.name, "path": str(child), "kind": "folder"})
        elif child.suffix.lower() in WORKBOOKS:
            entries.append({"name": child.name, "path": str(child), "kind": "workbook"})
    return {"path": str(path), "parent": str(path.parent) if path.parent != path else None, "entries": entries}


def _check(workbook: Path, screenshots: Path | None) -> dict:
    """The pages a migration of ``workbook`` will make, and which have Tableau screenshots in
    ``screenshots``, matched as the run matches them.

    The pages come from the first pass's own mapping (its rule-based router, no LLM), so a sheet
    with nothing to draw, a story or an empty dashboard isn't listed. Only an ambiguous sheet the
    LLM routes differently in the run could make the list differ.
    """

    from t2pbi.fidelity.references import match_screenshots
    from t2pbi.ingest import load_workbook
    from t2pbi.mapping.model_mapper import map_model
    from t2pbi.mapping.report import MigrationReport
    from t2pbi.mapping.visual_mapper import map_visuals
    from t2pbi.parse import parse_workbook

    if not workbook.is_file() or workbook.suffix.lower() not in WORKBOOKS:
        raise HTTPException(400, "Choose a Tableau workbook (.twb or .twbx).")
    try:
        parsed = parse_workbook(load_workbook(workbook))
        made = map_visuals(parsed, map_model(parsed, MigrationReport()).model, MigrationReport())
    except Exception as exc:  # a workbook t2pbi can't read: say so in the form
        raise HTTPException(400, f"Couldn't read the workbook: {exc}") from exc
    dashboards = {d.name for d in parsed.dashboards}
    pages = [(p.display_name, "tooltip" if p.tooltip else "dashboard" if p.display_name in dashboards else "sheet")
             for p in made]
    names = {name for name, _ in pages}
    # As nodes._screenshots: matched against every sheet, so a picture of a sheet that is only a
    # visual on a dashboard isn't taken for a misnamed folder; only pages are judged.
    sheets = [ws.name for ws in parsed.worksheets] + [d.name for d in parsed.dashboards]
    shots = match_screenshots(screenshots, sheets) if screenshots is not None else None
    return {
        "pages": [{"name": name, "kind": kind, "screenshots": len(shots.images.get(name, [])) if shots else 0}
                  for name, kind in pages],
        "not_judged": [s for s in shots.images if s not in names] if shots else [],
        "unmatched": list(shots.unmatched) if shots else [],
        "loose": list(shots.loose) if shots else [],
        "screenshots_folder": bool(screenshots and screenshots.is_dir()),
        "packaged": workbook.suffix.lower() == ".twbx",
    }


def serve(root: Path, *, port: int = 8765, open_browser: bool = True) -> int:
    """Run the UI until Ctrl+C. Runs it started keep going after it stops."""

    import uvicorn

    root.mkdir(parents=True, exist_ok=True)
    samples = Path(__file__).resolve().parents[3] / "samples"
    app = create_app(root, port=port, browse_start=samples if samples.is_dir() else None)
    url = f"http://127.0.0.1:{port}/"
    print(f"t2pbi UI: {url}  (runs in {root.resolve()}; Ctrl+C to quit, runs keep going)")
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
    return 0

