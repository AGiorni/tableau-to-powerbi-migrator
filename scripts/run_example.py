"""Run the whole pipeline on local examples, each into a folder of its own, for inspection after.

    python scripts/run_example.py hr_attrition web_traffic

Each example is ``samples/local/<example>/``: its workbook (``<example>.twbx`` or ``.twb``) and,
optionally, ``screenshots/<sheet>/*.png`` for the visual judge. It is migrated with refinement,
its packaged data and its screenshots, exactly as the CLI would (``migrate()``, the one runner),
with the live log and a run recorder (t2pbi.observe.recorder) attached. Each run goes to
``out/<example>/<YYYY-MM-DD_HHMM>_<id>/``:

    README.md            what's here, the settings, the outcome, the LLM health box
    handover.md          the developer's brief          problems.csv/.json  the problem ledger
    costs.md             time, calls, tokens, cost      run_stats.json      the same, as data
    live.log             the live log                   report.json         every issue reported
    builds/first-pass/   the project as the first pass wrote it
    builds/refined/      the project the run ends on
    project/             the working folder (git history, .refine/, data/)

Examples run one after the other (one Power BI Desktop at a time). Needs what the CLI needs: the
validators, Desktop's tools and Azure OpenAI (.env).
"""

from __future__ import annotations

import argparse
import json
import secrets
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

from t2pbi.config import load_azure_openai_config, load_env_file, load_prices
from t2pbi.desktop import missing_desktop
from t2pbi.graph import MigrationContext, migrate
from t2pbi.llm import build_chat_model, check_available
from t2pbi.mapping.report import IssueSeverity
from t2pbi.observe import LiveLog
from t2pbi.observe.phoenix import enable_phoenix
from t2pbi.observe.recorder import RunRecorder
from t2pbi.observe.run_report import costs_markdown, duration, health_console, health_markdown
from t2pbi.refine.workspace import Workspace, WorkspaceError
from t2pbi.validate import missing_validators

ROOT = Path(__file__).resolve().parents[1]


class _Tee:
    """The live log on the terminal and in the run's live.log."""

    def __init__(self, *streams) -> None:
        self.streams = streams
        self.encoding = "utf-8"

    def write(self, text: str) -> None:
        for stream in self.streams:
            try:
                stream.write(text)
            except UnicodeEncodeError:  # the Windows console's code page
                stream.write(text.encode(getattr(stream, "encoding", None) or "ascii", "replace").decode(
                    getattr(stream, "encoding", None) or "ascii"))

    def flush(self) -> None:
        for stream in self.streams:
            stream.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("examples", nargs="+", help="Folder names under samples/local (e.g. hr_attrition).")
    parser.add_argument("--samples", default=str(ROOT / "samples" / "local"))
    parser.add_argument("--out", default=str(ROOT / "out"))
    args = parser.parse_args(argv)

    load_env_file()
    missing = missing_validators() + missing_desktop()
    if missing:
        print("Needs: " + "; ".join(missing), file=sys.stderr)
        return 2
    chat = build_chat_model()
    problem = "Azure OpenAI isn't configured" if chat is None else check_available(chat)
    if problem is not None:
        print(f"The LLM isn't answering: {problem}", file=sys.stderr)
        return 2
    enable_phoenix()

    boxes = []
    for name in args.examples:
        folder = Path(args.samples) / name
        workbook = next((p for p in sorted(folder.glob("*.twb*")) if p.suffix in (".twbx", ".twb")), None)
        if workbook is None:
            print(f"{name}: no workbook in {folder}", file=sys.stderr)
            continue
        run_dir = Path(args.out) / name / f"{datetime.now(UTC).astimezone():%Y-%m-%d_%H%M}_{secrets.token_hex(3)}"
        boxes.append(run_example(name, workbook, folder / "screenshots", run_dir, chat))
    print("\n" + "\n\n".join(boxes))
    return 0


def run_example(name: str, workbook: Path, screenshots: Path, run_dir: Path, chat) -> str:
    """Migrate one example into ``run_dir`` and write its pages; returns its LLM health line."""

    project_dir = run_dir / "project"
    project_dir.mkdir(parents=True)
    started = datetime.now(UTC).astimezone()
    print(f"\n=== {name}: {run_dir}", file=sys.stderr)
    with (run_dir / "live.log").open("w", encoding="utf-8") as log_file:
        live = LiveLog(stream=_Tee(sys.stderr, log_file), max_round_steps=MigrationContext.max_round_steps)
        with RunRecorder() as recorder:
            context = MigrationContext(
                chat_model=chat, refine=True, use_packaged_data=True,
                reference_images=str(screenshots) if screenshots.is_dir() else None,
                callbacks=(live, recorder),
            )
            result = migrate(workbook, project_dir, context)

    config, prices = load_azure_openai_config(), load_prices()
    summary = recorder.summary(prices)
    (run_dir / "report.json").write_text(json.dumps(result.report.model_dump(mode="json"), indent=2), encoding="utf-8")

    builds = _export_builds(result.pbip_path, run_dir / "builds")
    for file in ("handover.md", "problems.csv", "problems.json"):
        if (project_dir / file).is_file():
            shutil.copy2(project_dir / file, run_dir / file)
    model = f"{config.deployment} (reasoning effort {config.reasoning_effort or 'the model default'})"
    (run_dir / "costs.md").write_text(costs_markdown(f"{name}, run {run_dir.name}", summary, model), encoding="utf-8")
    meta = {
        "example": name, "run": run_dir.name, "started": started.isoformat(timespec="seconds"),
        "workbook": str(workbook), "deployment": config.deployment, "api_version": config.api_version,
        "reasoning_effort": config.reasoning_effort, "timeout_seconds": config.timeout,
        "max_rounds": context.max_rounds, "round_size": context.round_size, "packaged_data": True,
        "max_layout_steps": context.max_layout_steps, "max_layout_looks": context.max_layout_looks,
        "screenshots": sorted(p.name for p in screenshots.iterdir() if p.is_dir()) if screenshots.is_dir() else [],
        "errors_left": result.errors, "stopped": result.stopped, "builds": builds,
    }
    (run_dir / "run_stats.json").write_text(json.dumps({"run": meta, **summary}, indent=2, default=str), encoding="utf-8")
    (run_dir / "README.md").write_text(_readme(meta, summary, result, project_dir), encoding="utf-8")
    return health_console(name, summary)


def _export_builds(pbip: Path | None, builds: Path) -> dict[str, str]:
    """The first-pass build (the project's first commit) and the build the run ends on (its last)."""

    if pbip is None:
        return {}
    workspace = Workspace(pbip)
    try:
        log = workspace.log()  # newest first
    except WorkspaceError:  # no refinement: no history, the project is the first pass
        shutil.copytree(pbip.parent, builds / "first-pass",
                        ignore=shutil.ignore_patterns(".git", ".refine", "data", "*.md", "problems.*"))
        return {"first-pass": "the project as written"}
    workspace.export(log[-1][0], builds / "first-pass")
    workspace.export(log[0][0], builds / "refined")
    return {"first-pass": f"commit {log[-1][0]}: {log[-1][1]}", "refined": f"commit {log[0][0]}: {log[0][1]}"}


def _readme(meta: dict, summary: dict, result, project_dir: Path) -> str:
    ends = next((i.message for i in result.report.issues if i.message.startswith("The project ends on round")), None)
    ran = next((i.message for i in result.report.issues if i.message.startswith("Refinement ran")), None)
    warnings = sum(i.severity is IssueSeverity.WARNING for i in result.report.issues)
    try:
        history = Workspace(result.pbip_path).log() if result.pbip_path else []
    except WorkspaceError:
        history = []
    lines = [f"# {meta['example']}: run {meta['run']}", ""]
    if meta["stopped"]:
        lines += [f"**The run stopped: the LLM stopped answering: {meta['stopped']}**", ""]
    lines += health_markdown(summary) + [""]
    lines += [
        "## Outcome", "",
        f"- Started {meta['started']}, took {duration(summary['seconds'])}.",
        f"- {ran or 'Refinement did not run.'}",
        f"- {ends or 'The project is the first pass.'}",
        f"- {len(meta['errors_left'])} error(s) left in the final build, {warnings} warning(s) in the report.",
        "",
        "## Settings", "",
        f"- Workbook: `{meta['workbook']}`, with its packaged data (Hyper extracts exported to CSV in `project/data`).",
        (f"- Model: deployment `{meta['deployment']}` (API {meta['api_version']}), reasoning effort "
         f"{meta['reasoning_effort'] or 'the model default'}, {meta['timeout_seconds']:.0f} s per attempt."),
        (f"- Refinement: up to {meta['max_rounds']} rounds of {meta['round_size']} problems; the project ends on "
         "the latest round that opens and validates."),
        (f"- Layout stage: before each assessment, on the pages changed; per page up to {meta['max_layout_steps']} "
         f"model calls and {meta['max_layout_looks']} looks at the page in Desktop."),
        f"- Tableau screenshots for the judge and the layout stage: {', '.join(meta['screenshots']) or 'none'}.",
        "",
        "## What's here", "",
        "| File | What |", "|---|---|",
        "| `handover.md` | The developer's brief: what each page is for, data, model, what's still open and why |",
        "| `problems.csv`, `problems.json` | Every problem found: where, what, when and how it was addressed, attempts |",
        "| `costs.md`, `run_stats.json` | Time by phase and by kind of work, model and tool calls, tokens, cost |",
        "| `live.log` | The live log, as printed during the run |",
        "| `report.json` | Every issue the run reported |",
        f"| `builds/first-pass/` | {meta['builds'].get('first-pass', 'not written')} |",
        f"| `builds/refined/` | {meta['builds'].get('refined', 'not written (no refinement)')} |",
        "| `project/` | The working folder: git history (one commit per round), `.refine/` (captures, judge records), `data/` |",
        "",
        ("Both builds read the workbook's data from `project/data` by absolute path: they open with the data "
         "as long as this folder stays where it is."),
    ]
    if history:
        lines += ["", "## History (`git log` in `project/`)", ""] + [f"- `{sha}` {subject}" for sha, subject in history]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.exit(main())
