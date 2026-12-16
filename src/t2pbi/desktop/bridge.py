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

from t2pbi.desktop.refusal import capture_dialog
from t2pbi.toolchain import command, find_node_tool, run_tool

_CLI = "powerbi-desktop"
_PIPE_DIR = "\\\\.\\pipe\\"
_PIPE_PREFIX = "pbi-desktop-bridge-"
_POLL_SECONDS = 3.0
# Desktop processes this Python process launched, so they can always be closed (close_all).
_LAUNCHED: set[int] = set()
# Dialog titles meaning Desktop refused the project: it will never open it. "Issues were found"
# is the load check of a PBIP's definition (a circular dependency between measures, a duplicate
# name, ...); its text is web content UI Automation can't read, so the dialog's window is captured
# as an image before it is closed (t2pbi.desktop.refusal).
_REFUSALS = ("Issues were found",)
# Another dialog (a sign-in, a prompt) holding the load this long with no file open is reported
# instead of waiting out the whole timeout.
_DIALOG_GRACE_SECONDS = 60.0
# Titles of the windows a process shows: its top-level windows and the dialogs inside them.
_DIALOGS_SCRIPT = """
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$AE = [System.Windows.Automation.AutomationElement]
$scope = [System.Windows.Automation.TreeScope]
$byPid = New-Object System.Windows.Automation.PropertyCondition($AE::ProcessIdProperty, {pid})
$isWindow = New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty, [System.Windows.Automation.ControlType]::Window)
foreach ($main in $AE::RootElement.FindAll($scope::Children, $byPid)) {{
  if ($main.Current.Name -notlike '*Power BI Desktop') {{ $main.Current.Name }}
  foreach ($d in $main.FindAll($scope::Children, $isWindow)) {{ $d.Current.Name }}
}}
"""


class BridgeError(RuntimeError):
    """The Desktop Bridge CLI failed or Desktop never became ready."""


class ProjectRefused(BridgeError):
    """Desktop refused the project: a fact about the files, not about this machine. ``image`` is
    the refusal dialog's window, when it could be captured."""

    def __init__(self, message: str, title: str, image: Path | None = None) -> None:
        super().__init__(message)
        self.title = title
        self.image = image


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


def desktop_installed() -> Path | None:
    """Where Power BI Desktop is installed, either kind: :func:`desktop_exe`, or the classic (MSI)
    install the bridge CLI finds by itself. None when it isn't."""

    found = desktop_exe()
    if found is not None or sys.platform != "win32":
        return found
    classic = Path(os.getenv("ProgramFiles", r"C:\Program Files")) / "Microsoft Power BI Desktop" / "bin" / "PBIDesktop.exe"
    return classic if classic.is_file() else None


def _run(*args: str, timeout: float = 120.0) -> dict:
    exe = find_node_tool(_CLI)
    if exe is None:
        raise BridgeError(f"{_CLI} not installed (npm ci in tools/)")
    env = dict(os.environ)
    found = desktop_exe()
    if found:
        env["PBI_DESKTOP_PATH"] = str(found)
    try:
        proc = run_tool(command(exe, *args), timeout=timeout, env=env)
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


def same_file(a: str | Path, b: str | Path) -> bool:
    return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))


def open_report(pbip: Path, timeout: float = 300.0, evidence_dir: Path | None = None) -> int:
    """Launch a Desktop on ``pbip`` and wait until it has the project open and accepts operations;
    returns that Desktop's process id.

    The Desktop is the one with a new pipe (not there before the launch) and ``pbip`` open: never
    a Desktop another run (or the user) had open, even one showing a file of the same name. If
    none shows up in time, the launched process is closed. Raises :class:`ProjectRefused` when
    Desktop refuses the project (its dialog's image saved in ``evidence_dir``, if given), and
    :class:`BridgeError` for anything else.
    """

    pbip = Path(pbip).resolve()
    before = bridge_pids()
    # The CLI's own wait would only find "a" Desktop (see the module docstring); this one is ours.
    try:
        payload = _run("open", str(pbip), "--timeout", "1", timeout=60)
    except BridgeError as exc:
        if "EPERM" not in str(exc) or sys.platform != "win32":
            raise
        # The Store's Desktop 2.160 (2026-12) refuses to be started by its file path ("spawn
        # EPERM", "Access is denied"), the CLI's way; opening the project through its file
        # association activates it as the Start menu does. The Desktop is found below like any.
        os.startfile(str(pbip))  # type: ignore[attr-defined]  # Windows only
        payload = {}
    launched_id = payload.get("launched", {}).get("launchedProcessId")
    launched = int(launched_id) if launched_id else None
    if launched:
        _LAUNCHED.add(launched)
    seen: dict[int, str] = {}
    shown: dict[tuple[int, str], float] = {}  # (pid, dialog title) -> when first seen
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for pid in sorted(bridge_pids() - before):
            try:
                state = instance(pid)
            except BridgeError:
                state = None  # still starting, or held by a dialog
            opened = (state or {}).get("currentFilePath") or ""
            seen[pid] = opened
            if state and state.get("bridgeStatus") == "connected" and opened and same_file(opened, pbip):
                if launched:
                    _LAUNCHED.discard(launched)
                _LAUNCHED.add(pid)
                return pid
            if not opened:
                _check_dialogs(pid, pbip, launched, shown, evidence_dir)
        time.sleep(_POLL_SECONDS)
    if launched:
        close(launched)
    others = "; ".join(f"pid {pid}: {path or 'no file yet'}" for pid, path in seen.items()) or "none"
    titles = sorted({title for _, title in shown})
    raise BridgeError(
        f"No new Desktop opened {pbip.name} within {timeout:.0f}s (new Desktops seen: {others}"
        + (f"; dialogs: {', '.join(titles)}" if titles else "")
        + "). If Desktop shows a sign-in dialog, sign in once and retry."
    )


def _check_dialogs(
    pid: int, pbip: Path, launched: int | None, shown: dict[tuple[int, str], float], evidence_dir: Path | None = None
) -> None:
    """Fail fast when a new Desktop, still without a file, shows a dialog: at once for one meaning
    Desktop refused the project, after a grace period for any other (sign-in, prompt).

    A refused Desktop is closed, after its dialog is captured: it never becomes usable, and left
    open it piles up across runs (with no file open it can't be told apart from another run's by
    its project, but it is dead for any run)."""

    now = time.monotonic()
    for title in dialogs(pid):
        if title in _REFUSALS:
            image = capture_dialog(pid, title, evidence_dir / f"refused-{pid}.png") if evidence_dir else None
            close(pid)
            if launched:
                close(launched)
            raise ProjectRefused(
                f"Desktop refused {pbip.name}: it showed '{title}' (a problem in the project's "
                "definition, such as a circular dependency between measures or calculated columns, or "
                "a duplicate name)",
                title=title, image=image,
            )
        first = shown.setdefault((pid, title), now)
        if now - first >= _DIALOG_GRACE_SECONDS:
            if launched:
                close(launched)
            raise BridgeError(
                f"Desktop has shown the dialog '{title}' for {now - first:.0f}s without opening "
                f"{pbip.name}. If it is a sign-in, sign in once and retry."
            )


def dialogs(pid: int) -> list[str]:
    """Titles of the dialogs Desktop ``pid`` shows (its other windows and the windows inside its
    main one), read with UI Automation. Empty off Windows or when they can't be read."""

    if sys.platform != "win32":
        return []
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _DIALOGS_SCRIPT.format(pid=int(pid))],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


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


def screenshot_page(pid: int, page_id: str, out_path: Path, scale: float = 1.0) -> Path:
    """Capture one page (by its PBIR page id) as a PNG at ``out_path``: a single capture, taken
    when Desktop says the page is ready. Use :func:`t2pbi.desktop.capture.capture_settled` for a
    picture to judge: a map, for one, is still drawing then."""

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


def close_if_showing(pid: int, pbip: str | Path) -> bool:
    """Close Desktop ``pid`` only if it has ``pbip`` open; whether it did. A process id alone is
    never trusted: after a crash or a reboot it may be another program's (``nodes.recover``, the
    supervisor UI's "Stop now")."""

    try:
        shown = (instance(pid) or {}).get("currentFilePath") or ""
    except BridgeError:
        shown = ""
    if shown and same_file(shown, pbip):
        close(pid)
        return True
    return False


def instances() -> list[dict]:
    """Every Desktop the bridge sees: each with its ``pid`` and ``currentFilePath``."""

    return list(_run("status").get("instances", []))


def showing(pbip: str | Path) -> list[int]:
    """The pids of every Desktop that has ``pbip`` open (none if the bridge can't tell)."""

    try:
        found = instances()
    except BridgeError:
        return []
    return [int(item["pid"]) for item in found
            if item.get("pid") and item.get("currentFilePath") and same_file(item["currentFilePath"], pbip)]


def close_showing(pbip: str | Path) -> list[int]:
    """Close every Desktop that has ``pbip`` open (the supervisor UI's "Stop now": a run cut off
    in the step that opened Desktop never saved its pid); the pids it closed."""

    closed = showing(pbip)
    for pid in closed:
        close(pid)
    return closed


def close_all() -> None:
    """Close every Desktop this process launched and hasn't closed yet (cleanup after failures)."""

    for pid in list(_LAUNCHED):
        close(pid)
