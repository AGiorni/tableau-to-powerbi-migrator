"""Starting, pausing, stopping and resuming runs, opening a copy of one in Desktop, and opening
what a finished run handed over, for the supervisor UI (the owner's decisions, 2026-12-15).

A run is a ``t2pbi migrate`` or ``t2pbi resume`` process of its own, started here detached from the
UI (closing the UI leaves it going) with its console output in ``.t2pbi/console.log``. Its
controls are files in its folder (``t2pbi.control``): a pause request the graph reads at its next
pause point, a stop request its heartbeat turns into Ctrl+C. Nothing here runs the graph.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from t2pbi import control
from t2pbi.desktop import bridge
from t2pbi.graph.pipeline import RunStatus, check_more_rounds, saved_run
from t2pbi.graph.state import MigrationState
from t2pbi.ui.runs import CONSOLE, HANDOVER, LEDGER, RUN_SETTINGS

# How long "Stop now" waits for the run to stop itself before killing its process.
STOP_WAIT = 30.0
VIEWS = "views"


class LaunchError(Exception):
    """A control that can't be done (shown to the user as it is)."""


def command() -> list[str]:
    """How to start ``t2pbi``: this Python, so the run uses the same install as the UI."""

    return [sys.executable, "-m", "t2pbi"]


def new_run_folder(root: Path, workbook: Path) -> Path:
    """``<root>/<workbook>/<YYYY-MM-DD_HHMM>``, made unique."""

    base = root / workbook.stem / f"{datetime.now(UTC).astimezone():%Y-%m-%d_%H%M}"
    folder, n = base, 1
    while folder.exists():
        n += 1
        folder = base.with_name(f"{base.name}_{n}")
    return folder


def start(root: Path, workbook: Path, *, screenshots: Path | None = None, budget: float | None = None,
          rounds: int | None = None, refine: bool = True, packaged_data: bool = False,
          spawn: Callable[[Path, list[str], str], int] | None = None) -> Path:
    """Start a migration of ``workbook`` in a new folder under ``root``; that folder."""

    if not workbook.is_file() or workbook.suffix.lower() not in (".twb", ".twbx"):
        raise LaunchError(f"Not a Tableau workbook: {workbook}")
    if screenshots is not None and not screenshots.is_dir():
        raise LaunchError(f"Not a folder: {screenshots}")
    folder = new_run_folder(root, workbook)
    args = ["migrate", str(workbook), "--out", str(folder)]
    if refine:
        args.append("--refine")
    if screenshots is not None:
        args += ["--reference-images", str(screenshots)]
    if budget is not None:
        args += ["--budget", f"{budget:g}"]
    if rounds is not None:
        args += ["--rounds", str(rounds)]
    if packaged_data:
        args.append("--use-packaged-data")
    (spawn or _spawn)(folder, args, "migrate")
    return folder


def resume(folder: Path, *, add_budget: float | None = None, finish: bool = False,
           spawn: Callable[[Path, list[str], str], int] | None = None) -> None:
    """Carry on a paused or cut-off run (``t2pbi resume``): continue, with more budget, or finish."""

    if not (folder / control.RUN_DIR / RUN_SETTINGS).is_file():
        raise LaunchError("Only a run started by t2pbi (it has its settings) can be resumed from here.")
    if control.is_running(control.process_info(folder)):
        raise LaunchError("The run is still going.")
    args = ["resume", str(folder)]
    if finish:
        args.append("--finish")
    elif add_budget:
        args += ["--add-budget", f"{add_budget:g}"]
    (spawn or _spawn)(folder, args, "resume")


def more_rounds(folder: Path, rounds: int, *, add_budget: float | None = None, problems: Sequence[str] = (),
                spawn: Callable[[Path, list[str], str], int] | None = None) -> None:
    """Give a finished run more rounds (``t2pbi resume --more-rounds N``), with more budget, on the
    ``problems`` picked (none: the usual order). The run checks all this again; checking here
    first says why at once."""

    if not (folder / control.RUN_DIR / RUN_SETTINGS).is_file():
        raise LaunchError("Only a run started by t2pbi (it has its settings) can be given more rounds from here.")
    if control.is_running(control.process_info(folder)):
        raise LaunchError("The run is still going.")
    saved = saved_run(folder)
    if saved.status is not RunStatus.FINISHED:
        raise LaunchError("Only a run that finished can be given more rounds; this one still has its own.")
    state = MigrationState.model_validate(saved.values)
    refused = check_more_rounds(state, problems)
    if refused:
        raise LaunchError(refused[0].upper() + refused[1:] + ".")
    pbip = _pbip(folder)
    if pbip is not None and bridge.showing(pbip):
        raise LaunchError(f"Power BI Desktop has {pbip.name} open. Close it first (save what you want to keep): the "
                          "rounds open their own Desktop and change the project's files.")
    args = ["resume", str(folder), "--more-rounds", str(rounds)]
    if add_budget:
        args += ["--add-budget", f"{add_budget:g}"]
    args += [f"--problem={key}" for key in dict.fromkeys(problems)]  # "=": a key is never read as an option
    (spawn or _spawn)(folder, args, "resume")


def pause(folder: Path) -> None:
    """Ask the run to pause at its next pause point: before its next round (or before refinement,
    or before a repair pass of the translator). A round in progress finishes."""

    if not control.is_running(control.process_info(folder)):
        raise LaunchError("The run isn't going.")
    control.request_pause(folder)


def cancel_pause(folder: Path) -> None:
    control.clear_pause_request(folder)


def stop(folder: Path, *, wait: float = STOP_WAIT, background: bool = True) -> None:
    """Stop the run now: its heartbeat interrupts it as Ctrl+C does (saved up to its last
    finished step; ``t2pbi resume`` redoes the step it was in). If it hasn't stopped within
    ``wait`` seconds its process is killed. Then any Desktop showing its project is closed."""

    info = control.process_info(folder)
    if not control.is_running(info):
        raise LaunchError("The run isn't going.")
    control.request_stop(folder)
    if background:
        threading.Thread(target=finish_stop, args=(folder, info, wait), name="t2pbi-stop", daemon=True).start()
    else:
        finish_stop(folder, info, wait)


def finish_stop(folder: Path, info: dict | None, wait: float, poll: float = 0.5) -> bool:
    """Wait for the run to stop; kill it if it doesn't; close its Desktop. Whether it had to be
    killed."""

    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if not control.is_running(control.process_info(folder)):
            break
        time.sleep(poll)
    killed = False
    if control.is_running(control.process_info(folder)) and info and info.get("pid"):
        _kill(int(info["pid"]))
        killed = True
    pbip = _pbip(folder)
    if pbip is not None:
        bridge.close_showing(pbip)
    return killed


def open_copy(folder: Path, opener: Callable[[Path], None] | None = None) -> Path:
    """Copy the project as its latest round left it and open the copy in Desktop; the copy's
    ``.pbip``. Never the working folder: the run's own Desktop may have it open, and saving there
    would overwrite the agent's work under git."""

    pbip = _pbip(folder)
    if pbip is None:
        raise LaunchError("The project hasn't been written yet.")
    name = pbip.stem
    head = _git(folder, "rev-parse", "--short", "HEAD")
    target = folder / control.RUN_DIR / VIEWS / (f"commit-{head}" if head else f"files-{datetime.now(UTC):%H%M%S}")
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    if head:  # refinement: the latest round's commit, exactly
        archive = subprocess.run(["git", "-C", str(folder), "archive", "--format=zip", "HEAD"],
                                 capture_output=True, timeout=120, check=False)
        if archive.returncode != 0:
            raise LaunchError("Couldn't read the latest round from git: " + archive.stderr.decode(errors="replace"))
        with zipfile.ZipFile(io.BytesIO(archive.stdout)) as zipped:
            zipped.extractall(target)
    else:  # the first pass: the project's own files
        for part in (f"{name}.pbip", f"{name}.Report", f"{name}.SemanticModel"):
            source = folder / part
            if source.is_dir():
                shutil.copytree(source, target / part)
            elif source.is_file():
                shutil.copy2(source, target / part)
    copy = target / f"{name}.pbip"
    if not copy.is_file():
        raise LaunchError("The copy has no .pbip file.")
    (opener or _open)(copy)
    return copy


def open_item(folder: Path, what: str, *, finished: bool, opener: Callable[[Path], None] | None = None,
              reveal: Callable[[Path], None] | None = None) -> Path:
    """Open what the run made: ``project`` (the project itself, in Desktop), ``folder`` (File
    Explorer, the project selected), ``handover`` or ``problems`` (by their file's association);
    what was opened. Every path is worked out here from the run's state, never taken from a request.

    The project itself only once the run has finished: a run that can still go on works in its
    folder (``open_copy`` opens a copy of its latest round instead). Finished, it is the developer's,
    and what they change shows in git on top of the last round."""

    pbip = _pbip(folder)
    project = pbip.parent if pbip is not None else folder
    if what == "folder":
        shown = pbip or folder
        (reveal or _reveal)(shown)
        return shown
    if what == "project":
        if pbip is None:
            raise LaunchError("The project hasn't been written yet.")
        if not finished:
            raise LaunchError("The run can still go on in this folder: open a copy of its latest round instead.")
        target = pbip
    elif what == "handover":
        target = project / HANDOVER
    elif what == "problems":
        target = project / LEDGER
    else:
        raise LaunchError(f"Nothing called {what!r} to open.")
    if not target.is_file():
        raise LaunchError(f"{target.name} hasn't been written yet: it is written when the run ends.")
    (opener or _open)(target)
    return target


# ---------------------------------------------------------------------------- helpers


def _spawn(folder: Path, args: list[str], what: str) -> int:
    """Start ``t2pbi <args>`` detached from the UI, its output in the run's console log; its pid."""

    run = folder / control.RUN_DIR
    run.mkdir(parents=True, exist_ok=True)
    log = (run / CONSOLE).open("a", encoding="utf-8")
    log.write(f"\n=== {datetime.now(UTC).astimezone():%Y-%m-%d %H:%M:%S} t2pbi {' '.join(args)}\n")
    log.flush()
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
    process = subprocess.Popen([*command(), *args], stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                               cwd=os.getcwd(), env=env, creationflags=flags, close_fds=True)
    log.close()
    # Until the run's own heartbeat starts (a second or two), say it is starting.
    now = datetime.now(UTC).isoformat(timespec="seconds")
    control.write_json(run / control.PROCESS, {"pid": process.pid, "command": what, "argv": args,
                                               "started": now, "beat": now, "launched_by": "ui"})
    return process.pid


def _kill(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=60, check=False)
    else:  # pragma: no cover - the UI runs where Desktop does, on Windows
        os.kill(pid, 9)


def _pbip(folder: Path) -> Path | None:
    path = saved_run(folder).values.get("pbip_path")
    if path and Path(path).is_file():
        return Path(path)
    return next(folder.glob("*.pbip"), None)


def _git(folder: Path, *args: str) -> str | None:
    if not (folder / ".git").exists():
        return None
    try:
        done = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def _open(path: Path) -> None:
    """Open a file the way double-clicking it does: a project in Power BI Desktop (it works with
    the Store build, which refuses a start by path), the ledger in Excel."""

    if sys.platform != "win32":  # pragma: no cover
        raise LaunchError("Power BI Desktop runs on Windows only.")
    os.startfile(str(path))  # a file the run or the UI wrote, opened by its association


def _reveal(path: Path) -> None:
    """Show ``path`` in File Explorer: a file selected in its folder, or a folder opened."""

    if sys.platform != "win32":  # pragma: no cover
        raise LaunchError("File Explorer is on Windows only.")
    if path.is_file():
        # explorer reads its own command line: the comma belongs to /select, the path is quoted
        subprocess.Popen(f'explorer /select,"{path}"')  # a path from the run's state; no shell
    else:
        os.startfile(str(path))
