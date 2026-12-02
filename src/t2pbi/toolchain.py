"""Locate the external tools t2pbi calls (Microsoft's Power BI CLIs and servers).

The tools are pinned in ``tools/package.json`` and installed with ``npm ci`` in ``tools/``, so a
run uses the same versions everywhere. Lookup order: ``$T2PBI_TOOLS_DIR/node_modules/.bin``, the
repository's ``tools/node_modules/.bin``, then ``PATH``. Every caller treats a missing tool as
"skip this step", never as a failure.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

# src/t2pbi/toolchain.py -> repository root (valid for the editable install used in development).
_REPO_TOOLS = Path(__file__).resolve().parents[2] / "tools"


def tools_dir() -> Path:
    """The folder holding the pinned tools: ``$T2PBI_TOOLS_DIR`` if set, else the repo's ``tools/``."""

    override = os.getenv("T2PBI_TOOLS_DIR")
    return Path(override) if override else _REPO_TOOLS


def find_node_tool(name: str) -> str | None:
    """Path to an npm-installed CLI, preferring the pinned copy over one on ``PATH``."""

    bin_dir = tools_dir() / "node_modules" / ".bin"
    for candidate in (bin_dir / f"{name}.cmd", bin_dir / name):
        if candidate.is_file():
            return str(candidate)
    return shutil.which(name)


def find_dotnet_tool(name: str) -> list[str] | None:
    """The argv prefix to run a .NET tool published to ``tools/<name>/bin/publish``, or None.

    Prefers the native launcher (``<name>.exe`` / ``<name>``) and falls back to ``dotnet
    <name>.dll``. Built with ``dotnet publish tools/<name> -c Release -o tools/<name>/bin/publish``.
    """

    publish = tools_dir() / name / "bin" / "publish"
    for launcher in (publish / f"{name}.exe", publish / name):
        if launcher.is_file():
            return [str(launcher)]
    dll = publish / f"{name}.dll"
    dotnet = shutil.which("dotnet")
    if dll.is_file() and dotnet:
        return [dotnet, str(dll)]
    return None


def dotnet_env() -> dict[str, str]:
    """Environment for running .NET tools quietly: no telemetry, no first-run or workload checks
    (the workload-update check otherwise kept the ``dotnet`` CLI hanging after each command)."""

    return {
        **os.environ,
        "DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE": "1",
        "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
        "DOTNET_NOLOGO": "1",
        "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
    }


def run_tool(argv: list[str], timeout: float, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run a tool and capture its UTF-8 output; raise ``subprocess.TimeoutExpired`` after
    ``timeout`` seconds, with the tool's whole process tree ended.

    ``subprocess.run(timeout=...)`` isn't enough on Windows: an npm shim runs as ``cmd /c`` →
    ``node``, the timeout kills only ``cmd``, and Python then waits for output pipes the ``node``
    grandchild still holds, forever (seen 2026-12-01: a Bridge ``reload`` against a Desktop stuck
    on "loading project" hung a run for half an hour past its 300 s timeout).
    """

    # UTF-8: the tools print JSON naming the user's own files and pages, which the Windows code
    # page can't always decode.
    proc = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=env,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _end_tree(proc)
        proc.communicate()  # the pipes close once every process holding them has ended
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def _end_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False)
    proc.kill()


def command(exe: str, *args: str) -> list[str]:
    """The argv to run ``exe``; Windows npm shims (.cmd/.bat) must go through ``cmd /c``."""

    argv = [exe, *args]
    if exe.lower().endswith((".cmd", ".bat")):
        argv = ["cmd", "/c", *argv]
    return argv
