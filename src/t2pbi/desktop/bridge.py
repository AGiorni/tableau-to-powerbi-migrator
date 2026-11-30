"""Drive a running Power BI Desktop through Microsoft's Desktop Bridge CLI (``powerbi-desktop``).

The CLI is pinned in ``tools/package.json``. Windows only. Each Desktop process exposes its own
named pipe, ``\\\\.\\pipe\\pbi-desktop-bridge-<pid>``; the CLI opens a project, reports what each
Desktop has open, reloads it from disk and captures pages as PNGs. One-time machine setup: Desktop
signed in (until then a sign-in dialog blocks the bridge with "Host is not ready").

**Several Desktops at once.** Two migrations can run side by side, each with its own Desktop
(checked with two copies of one project open together, 2026-11-30): every Desktop has its own pipe,
engine and data. But the CLI's ``open`` reports *the first Desktop it can connect to*, which is
another run's when one is already open, so its pid is never used: a run's Desktop is the new pipe
whose Desktop has this run's project file open (:func:`open_report`). Each run writes to its own
folder, so that path is unique. A run only ever closes a Desktop it identified that way, or the
process it launched itself.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from t2pbi.fidelity.references import normalize_name
from t2pbi.toolchain import command, find_node_tool

_CLI = "powerbi-desktop"
_PIPE_DIR = "\\\\.\\pipe\\"
_PIPE_PREFIX = "pbi-desktop-bridge-"
_POLL_SECONDS = 3.0
# Desktop processes this Python process launched, so they can always be closed (close_all).
_LAUNCHED: set[int] = set()


class BridgeError(RuntimeError):
    """The Desktop Bridge CLI failed or Desktop never became ready."""


def available() -> bool:
    return sys.platform == "win32" and find_node_tool(_CLI) is not None


def desktop_exe() -> Path | None:
    """PBIDesktop.exe: ``$PBI_DESKTOP_PATH`` if it exists, else the Microsoft Store install.

    The bridge CLI finds the classic (MSI) install itself but not the Store one, whose folder name
    changes with every Desktop update — so it is looked up here rather than hard-coded.
    """

    configured = os.getenv("PBI_DESKTOP_PATH")
    if configured and Path(configured).is_file():
        return Path(configured)
    if sys.platform != "win32":
        return None
    try:
        location = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-AppxPackage -Name Microsoft.MicrosoftPowerBIDesktop).InstallLocation"],
            capture_output=True, text=True, timeout=60, check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    exe = Path(location) / "bin" / "PBIDesktop.exe" if location else None
    return exe if exe and exe.is_file() else None


def _run(*args: str, timeout: float = 120.0) -> dict:
    exe = find_node_tool(_CLI)
    if exe is None:
        raise BridgeError(f"{_CLI} not installed (npm ci in tools/)")
    env = dict(os.environ)
    found = desktop_exe()
    if found:
        env["PBI_DESKTOP_PATH"] = str(found)
    try:
        # The CLI prints UTF-8 (JSON naming the user's own files and pages); Windows would decode it
        # with the console code page and fail on the first character outside it.
        proc = subprocess.run(
            command(exe, *args), capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False, env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise BridgeError(f"{_CLI} {args[0]} timed out after {timeout:.0f}s") from exc
    try:
        payload = json.loads(proc.stdout)
    except ValueError as exc:
        raise BridgeError(f"{_CLI} {args[0]}: unreadable output: {proc.stdout[:300]} {proc.stderr[:300]}") from exc
    if payload.get("status") == "error":
        error = payload.get("error", {})
        raise BridgeError(f"{_CLI} {args[0]}: {error.get('code')}: {error.get('message')}")
    return payload


def bridge_pids() -> set[int]:
    """Process ids of the running Desktops, one per bridge pipe."""

    try:
        names = os.listdir(_PIPE_DIR)
    except OSError:
        return set()
    suffixes = (name[len(_PIPE_PREFIX):] for name in names if name.startswith(_PIPE_PREFIX))
    return {int(s) for s in suffixes if s.isdigit() and int(s) > 0}


def _same_file(a: str | Path, b: str | Path) -> bool:
    return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))


def open_report(pbip: Path, timeout: float = 300.0) -> int:
    """Launch a Desktop on ``pbip`` and wait until it has the project open and accepts operations;
    returns that Desktop's process id.

    The Desktop is the one with a new pipe (not there before the launch) and ``pbip`` open: never
    a Desktop another run (or the user) had open, even one showing a file of the same name. If
    none shows up in time, the launched process is closed.
    """

    pbip = Path(pbip).resolve()
    before = bridge_pids()
    # The CLI's own wait would only find "a" Desktop (see the module docstring); this one is ours.
    payload = _run("open", str(pbip), "--timeout", "1", timeout=60)
    launched = payload.get("launched", {}).get("launchedProcessId")
    if launched:
        _LAUNCHED.add(int(launched))
    seen: dict[int, str] = {}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for pid in sorted(bridge_pids() - before):
            try:
                state = instance(pid)
            except BridgeError:
                continue  # still starting
            opened = (state or {}).get("currentFilePath") or ""
            seen[pid] = opened
            if state and state.get("bridgeStatus") == "connected" and opened and _same_file(opened, pbip):
                if launched:
                    _LAUNCHED.discard(int(launched))
                _LAUNCHED.add(pid)
                return pid
        time.sleep(_POLL_SECONDS)
    if launched:
        close(int(launched))
    others = "; ".join(f"pid {pid}: {path or 'no file yet'}" for pid, path in seen.items()) or "none"
    raise BridgeError(
        f"No new Desktop opened {pbip.name} within {timeout:.0f}s (new Desktops seen: {others}). "
        "If Desktop shows a sign-in dialog, sign in once and retry."
    )


def instance(pid: int) -> dict | None:
    """The bridge's view of Desktop ``pid``, or None if it isn't connected (yet)."""

    payload = _run("status", "--pid", str(pid))
    return next((i for i in payload.get("instances", []) if i.get("pid") == pid), None)


def child_processes(pid: int) -> set[int]:
    """Process ids of the processes ``pid`` started (Desktop starts its own model engine)."""

    if sys.platform != "win32":
        return set()
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ParentProcessId={int(pid)}').ProcessId"],
            capture_output=True, text=True, timeout=60, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {int(line) for line in out.split() if line.strip().isdigit()}


def screenshot_all(pid: int, out_dir: Path, scale: float = 1.0, settle_ms: int = 5000) -> dict[str, Path]:
    """Capture every page as a PNG in ``out_dir``; returns page display name -> file."""

    out_dir.mkdir(parents=True, exist_ok=True)
    pages = (instance(pid) or {}).get("pages", [])
    _run(
        "screenshot-all", "--pid", str(pid), "--output-dir", str(out_dir), "--scale", str(scale),
        "--settle", str(settle_ms), "--wait-seconds", "120", timeout=600,
    )
    files = {normalize_name(p.stem): p for p in out_dir.glob("*.png")}
    shots = {}
    for page in pages:
        name = page.get("displayName", "")
        if normalize_name(name) in files:
            shots[name] = files[normalize_name(name)]
    return shots


def screenshot_page(pid: int, page_id: str, out_path: Path, scale: float = 1.0) -> Path:
    """Capture one page (by its PBIR page id) as a PNG at ``out_path``."""

    out_path.parent.mkdir(parents=True, exist_ok=True)
    _run(
        "screenshot", page_id, "--pid", str(pid), "--output", str(out_path), "--scale", str(scale),
        "--wait-seconds", "120", timeout=300,
    )
    if not out_path.is_file():
        raise BridgeError(f"no screenshot was written to {out_path}")
    return out_path


def reload(pid: int) -> None:
    """Make Desktop re-read the project from disk (after files changed); loaded data is kept."""

    _run("reload", "--pid", str(pid), "--wait-seconds", "120", timeout=300)


def close(pid: int) -> None:
    """Stop the Desktop process (and its engine) that this run launched."""

    subprocess.run(
        ["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=60, check=False
    )
    _LAUNCHED.discard(pid)


def close_all() -> None:
    """Close every Desktop this process launched and hasn't closed yet (cleanup after failures)."""

    for pid in list(_LAUNCHED):
        close(pid)
