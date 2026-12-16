"""What this machine has, and lacks, to run t2pbi: every piece at once, each with how to get it.

``t2pbi check`` prints it, and ``scripts/setup.ps1`` ends with it. The checks a run makes before it
starts (``cli._context``) stop at the first group missing; this lists everything, so a new machine
is set up in one pass. It never prints a setting's value, only whether it is there.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from t2pbi.config import load_azure_openai_config, load_env_file, load_prices
from t2pbi.desktop import bridge, missing_desktop
from t2pbi.llm import build_chat_model, check_available
from t2pbi.validate import missing_validators

_REPO = Path(__file__).resolve().parents[2]
# The supervisor UI's built page (t2pbi.ui.server.DIST, not imported: that needs the ui extra).
_UI_PAGE = _REPO / "ui" / "dist" / "index.html"


@dataclass(frozen=True)
class Check:
    """One piece: whether it's here, what was found or how to get it, and whether runs need it."""

    name: str
    ok: bool
    detail: str = ""
    required: bool = True


def run_checks(*, offline: bool = False) -> list[Check]:
    """Every check, in the order setup goes. ``offline`` skips the LLM's test call."""

    return [
        _python(),
        _git(),
        _node(),
        _dotnet(),
        *_from_list("the validators (TMDL, PBIR)", missing_validators()),
        _desktop(),
        *_from_list("Power BI Desktop's tools (Bridge CLI, Authoring MCP server) and its EULA", missing_desktop()),
        *_ui(),
        _hyper(),
        *_llm(offline),
        _prices(),
    ]


def ready(checks: list[Check]) -> bool:
    return all(c.ok for c in checks if c.required)


def render(checks: list[Check]) -> str:
    """The checks as text, one line each, then what to do next. ASCII only (Windows consoles)."""

    lines = ["What t2pbi needs on this machine:", ""]
    for check in checks:
        mark = "ok" if check.ok else "MISSING" if check.required else "optional"
        lines.append(f"  {mark:<9} {check.name}" + (f": {check.detail}" if check.detail else ""))
    missing = [c for c in checks if c.required and not c.ok]
    lines.append("")
    if missing:
        lines.append(f"{len(missing)} required piece(s) missing. Fix them, then run t2pbi check again "
                     "(scripts\\setup.ps1 does most of it).")
    else:
        ui = all(c.ok for c in checks if c.name.startswith("the supervisor UI"))
        lines.append("Ready. Sign in to Power BI Desktop once (open it, sign in, close it), then: "
                     + ("t2pbi ui" if ui else "t2pbi migrate <workbook> --out <folder>"))
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------
# The checks
# --------------------------------------------------------------------------------------------


def _python() -> Check:
    version = ".".join(str(n) for n in sys.version_info[:3])
    ok = sys.version_info >= (3, 11)
    return Check(f"Python {version}", ok, "" if ok else "t2pbi needs Python 3.11 or later")


def _git() -> Check:
    out = _first_line(["git", "--version"])
    if out is None:
        return Check("git", False, "refinement keeps each round as a git commit: winget install Git.Git")
    return Check(out, True)


def _node() -> Check:
    """Node.js runs Microsoft's Power BI tools (20 or later) and builds the UI (Vite: 20.19 or later,
    or 22.12 or later)."""

    out = _first_line(["node", "--version"])
    if out is None:
        return Check("Node.js", False, "winget install OpenJS.NodeJS.LTS")
    match = re.match(r"v?(\d+)\.(\d+)", out)
    version = (int(match[1]), int(match[2])) if match else (0, 0)
    ok = version >= (22, 12) or (20, 19) <= version < (21, 0)
    return Check(f"Node.js {out.lstrip('v')}", ok, "" if ok else "needs 20.19+ or 22.12+: winget install OpenJS.NodeJS.LTS")


def _dotnet() -> Check:
    """The TMDL validator targets .NET 8: built with any SDK from 8 on, it runs on the 8 runtime."""

    if shutil.which("dotnet") is None:
        return Check(".NET 8", False, "the TMDL validator runs on it: winget install Microsoft.DotNet.SDK.8")
    runtimes = _output(["dotnet", "--list-runtimes"]) or ""
    if re.search(r"^Microsoft\.NETCore\.App 8\.", runtimes, re.MULTILINE):
        return Check(".NET 8 runtime", True)
    return Check(".NET 8 runtime", False, "the TMDL validator runs on it: winget install Microsoft.DotNet.SDK.8")


def _from_list(name: str, missing: list[str]) -> list[Check]:
    """One check per item an existing ``missing_*`` function lists (its text is 'what: how'), or
    one passed check for the group."""

    if not missing:
        return [Check(name, True)]
    checks = []
    for item in missing:
        what, _, how = item.partition(": ")
        checks.append(Check(what, False, how))
    return checks


def _desktop() -> Check:
    if sys.platform != "win32":
        return Check("Power BI Desktop", False, "it runs on Windows only")
    configured = os.getenv("PBI_DESKTOP_PATH")
    # A run ignores a path that names no file (a Store update renames its folder) and looks it up.
    stale = configured and not Path(configured).is_file()
    note = "; PBI_DESKTOP_PATH names no file, so it's ignored: leave it empty in .env" if stale else ""
    found = bridge.desktop_installed()
    if found is None:
        return Check("Power BI Desktop", False, "winget install Microsoft.PowerBI (or from the Microsoft Store)" + note)
    kind = ("PBI_DESKTOP_PATH" if configured and not stale else
            "the Microsoft Store version" if "WindowsApps" in found.parts else "the classic install")
    return Check("Power BI Desktop", True, kind + note)


def _ui() -> list[Check]:
    absent = [m for m in ("fastapi", "uvicorn", "markdown_it") if not _installed(m)]
    return [
        Check("the supervisor UI's packages, for t2pbi ui", not absent,
              'pip install -e ".[ui]"' if absent else "", required=False),
        Check("the supervisor UI's page, for t2pbi ui", _UI_PAGE.is_file(),
              "" if _UI_PAGE.is_file() else "npm ci, then npm run build, in ui/", required=False),
    ]


def _hyper() -> Check:
    ok = _installed("tableauhyperapi")
    return Check("Tableau's Hyper API, for --use-packaged-data", ok,
                 "" if ok else 'pip install -e ".[extract]"', required=False)


def _llm(offline: bool) -> list[Check]:
    env = load_env_file()
    settings = Check(
        "settings (.env)", env is not None,
        str(env) if env else "copy .env.example to .env and fill it in (scripts\\setup.ps1 asks for each)",
        required=False,  # real environment variables can stand in for it
    )
    try:
        config = load_azure_openai_config()
    except ValueError as exc:
        return [settings, Check("Azure OpenAI", False, str(exc))]
    if not config.is_configured:
        return [settings, Check("Azure OpenAI", False,
                                "set T2PBI_AZURE_OPENAI_ENDPOINT and T2PBI_AZURE_OPENAI_DEPLOYMENT in .env")]
    configured = Check("Azure OpenAI configured", True,
                       "with a key" if config.api_key else "with your Azure sign-in (az login)")
    if offline:
        return [settings, configured]
    try:
        problem = check_available(build_chat_model(config))
    except Exception as exc:  # noqa: BLE001 - a model that can't even be built doesn't answer either
        problem = f"{type(exc).__name__}: {exc}"
    return [settings, configured, Check("Azure OpenAI answers a test call", problem is None, problem or "")]


def _prices() -> Check:
    name = "the model's prices, for a budget"
    try:
        known = load_prices().known
    except ValueError as exc:
        return Check(name, False, str(exc), required=False)
    how = "set T2PBI_PRICE_INPUT, T2PBI_PRICE_CACHED_INPUT and T2PBI_PRICE_OUTPUT in .env"
    return Check(name, known, "" if known else how, required=False)


def _installed(module: str) -> bool:
    return importlib.util.find_spec(module) is not None


def _first_line(argv: list[str]) -> str | None:
    out = _output(argv)
    return out.strip().splitlines()[0] if out and out.strip() else None


def _output(argv: list[str]) -> str | None:
    """A command's output, or None when it isn't installed or fails."""

    exe = shutil.which(argv[0])
    if exe is None:
        return None
    try:
        proc = subprocess.run([exe, *argv[1:]], capture_output=True, text=True, timeout=60, check=False,
                              env={**os.environ, "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
                                   "DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE": "1", "DOTNET_NOLOGO": "1"})
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None
