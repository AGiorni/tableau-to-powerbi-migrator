"""Controlling a run from outside its process: is it alive, stop it, pause it (the supervisor UI,
the owner's decisions, 2026-12-15).

A run is one ``t2pbi migrate`` or ``t2pbi resume`` process; the UI starts it and only reads its
folder (``<out>/.t2pbi/``) after, so closing the UI leaves the run going. Three files there:

- ``process.json``: the run's heartbeat (:class:`Heartbeat`): its pid, its command, when it
  started, and its last beat, rewritten every couple of seconds while the process lives; its exit
  code and end time when it ends. A run whose beat is fresh is running. Its pid is a hint only (a
  pid can belong to another program after a crash or a reboot): a beat that stops means the
  process has gone, however it went.
- ``stop.request``: "stop now". The heartbeat's thread sees it, deletes it and interrupts the main
  thread, as Ctrl+C does: the CLI's own Ctrl+C path then stops the run, saved up to its last
  finished step, and ``t2pbi resume`` recovers it (``nodes.recover``). The UI kills the process
  outright if it doesn't end in time.
- ``pause.request``: "pause at the next stop point". The graph's pause gates read it
  (``nodes._pause_due``): the run pauses there as when its budget is spent, losing nothing. The
  ``pause`` node clears it once the user has answered.
"""

from __future__ import annotations

import _thread
import json
import os
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

# Where a run keeps what it needs to pause, resume and be watched: its checkpoints
# (t2pbi.graph.checkpoint), its spending, its settings, its event log and these files. Defined
# here, below the graph, so the graph's nodes can read a request without an import cycle.
RUN_DIR = ".t2pbi"
PROCESS = "process.json"
STOP_REQUEST = "stop.request"
PAUSE_REQUEST = "pause.request"
# A beat every BEAT seconds; a run whose last beat is older than FRESH has stopped.
BEAT = 2.0
FRESH = 10.0


def run_dir(out_dir: str | Path) -> Path:
    return Path(out_dir) / RUN_DIR


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def write_json(path: Path, data: dict) -> None:
    """Write ``data`` whole or not at all (a reader never sees half a file)."""

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class Heartbeat:
    """The run's heartbeat and stop watch, for as long as the ``with`` block lasts (the CLI wraps
    a run in one). ``interrupt`` is what a stop request calls (the main thread's Ctrl+C)."""

    def __init__(self, out_dir: str | Path, command: str, *, beat: float | None = None,
                 interrupt: Callable[[], None] | None = None) -> None:
        self.folder = run_dir(out_dir)
        self.path = self.folder / PROCESS
        self.beat = beat if beat is not None else BEAT
        self.interrupt = interrupt or _thread.interrupt_main
        self.exit_code: int | None = None
        self.stopped_by_request = False
        self._done = threading.Event()
        self._thread: threading.Thread | None = None
        self._record: dict[str, Any] = {
            "pid": os.getpid(), "command": command, "argv": sys.argv[1:], "started": _now(), "beat": _now(),
        }

    def __enter__(self) -> Self:
        (self.folder / STOP_REQUEST).unlink(missing_ok=True)  # an old request is not for this process
        write_json(self.path, self._record)
        self._thread = threading.Thread(target=self._run, name="t2pbi-heartbeat", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._done.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._record |= {"beat": _now(), "ended": _now(), "exit_code": self.exit_code}
        try:
            write_json(self.path, self._record)
        except OSError:
            pass

    def _run(self) -> None:
        while not self._done.wait(self.beat):
            try:
                self._record["beat"] = _now()
                write_json(self.path, self._record)
                stop = self.folder / STOP_REQUEST
                if stop.exists():
                    stop.unlink(missing_ok=True)
                    self.stopped_by_request = True
                    self.interrupt()
            except OSError:
                continue  # a beat missed (a file in use) is not worth stopping a run for


def process_info(out_dir: str | Path) -> dict | None:
    """The run's ``process.json``, or None when it has none (or it can't be read)."""

    try:
        return json.loads((run_dir(out_dir) / PROCESS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def is_running(info: dict | None, now: float | None = None) -> bool:
    """Whether a run's process is alive: it hasn't ended and its last beat is fresh."""

    if not info or info.get("ended"):
        return False
    try:
        beat = datetime.fromisoformat(info["beat"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return False
    return (time.time() if now is None else now) - beat < FRESH


def request_stop(out_dir: str | Path) -> None:
    folder = run_dir(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / STOP_REQUEST).write_text(_now() + "\n", encoding="utf-8")


def request_pause(out_dir: str | Path) -> None:
    folder = run_dir(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / PAUSE_REQUEST).write_text(_now() + "\n", encoding="utf-8")


def pause_requested(out_dir: str | Path) -> bool:
    return (run_dir(out_dir) / PAUSE_REQUEST).exists()


def clear_pause_request(out_dir: str | Path) -> None:
    (run_dir(out_dir) / PAUSE_REQUEST).unlink(missing_ok=True)


def clear_requests(out_dir: str | Path) -> None:
    """Forget a stop or pause request left over: a new run starts without one."""

    for name in (STOP_REQUEST, PAUSE_REQUEST):
        (run_dir(out_dir) / name).unlink(missing_ok=True)
