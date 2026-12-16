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

A run can have a spending budget (``--budget 2``, in T2PBI_PRICE_CURRENCY; needs the prices in
.env). Spent, it pauses before its next round, saved, with what it cost in its README; carry it on
or end it with

    python scripts/run_example.py --resume out/<example>/<run> --add-budget 2
    python scripts/run_example.py --resume out/<example>/<run> --finish

An LLM that stops answering pauses it the same way (resume without --add-budget once it answers).
"""

from __future__ import annotations

import argparse
import json
import secrets
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

from t2pbi import control
from t2pbi.config import load_azure_openai_config, load_budget, load_env_file, load_prices
from t2pbi.desktop import missing_desktop
from t2pbi.graph import MigrationContext, migrate, resume
from t2pbi.graph.checkpoint import run_dir as saved_run_dir
from t2pbi.llm import build_chat_model, check_available
from t2pbi.mapping.report import IssueSeverity
from t2pbi.observe import LiveLog
from t2pbi.observe.budget import BudgetMeter
from t2pbi.observe.phoenix import enable_phoenix
from t2pbi.observe.recorder import RunRecorder
from t2pbi.observe.run_report import costs_markdown, duration, health_console, health_markdown
from t2pbi.refine.workspace import Workspace, WorkspaceError
from t2pbi.validate import missing_validators

ROOT = Path(__file__).resolve().parents[1]
# A run's own settings, so it can be resumed.
SETTINGS = "example.json"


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
    parser.add_argument("examples", nargs="*", help="Folder names under samples/local (e.g. hr_attrition).")
    parser.add_argument("--samples", default=str(ROOT / "samples" / "local"))
    parser.add_argument("--out", default=str(ROOT / "out"))
    parser.add_argument("--budget", type=float, help="What each run may spend (default: T2PBI_BUDGET).")
    parser.add_argument("--resume", metavar="RUN", help="Carry on a paused run (its folder), or end it.")
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--add-budget", type=float, metavar="AMOUNT", help="With --resume: give it this much more.")
    what.add_argument("--finish", action="store_true", help="With --resume: end the run now.")
    args = parser.parse_args(argv)
    if bool(args.resume) == bool(args.examples):
        parser.error("name the examples to run, or --resume a paused run")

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

    if args.resume:
        action = {"action": "finish"} if args.finish else {"action": "continue", "add_budget": args.add_budget}
        print("\n" + run_example(Path(args.resume), chat, action=action))
        return 0

    budget = args.budget if args.budget is not None else load_budget()
    boxes = []
    for name in args.examples:
        folder = Path(args.samples) / name
        workbook = next((p for p in sorted(folder.glob("*.twb*")) if p.suffix in (".twbx", ".twb")), None)
        if workbook is None:
            print(f"{name}: no workbook in {folder}", file=sys.stderr)
            continue
        run_dir = Path(args.out) / name / f"{datetime.now(UTC).astimezone():%Y-%m-%d_%H%M}_{secrets.token_hex(3)}"
        run_dir.mkdir(parents=True)
        (run_dir / SETTINGS).write_text(json.dumps({
            "example": name, "workbook": str(workbook), "screenshots": str(folder / "screenshots"), "budget": budget,
            "started": datetime.now(UTC).astimezone().isoformat(timespec="seconds"),
        }, indent=2) + "\n", encoding="utf-8")
        boxes.append(run_example(run_dir, chat))
    print("\n" + "\n\n".join(boxes))
    return 0


def run_example(run_dir: Path, chat, action: dict | None = None) -> str:
    """Migrate the example ``run_dir`` was set up for (or, with ``action``, resume it) and write its
    pages; returns its LLM health line."""

    settings = json.loads((run_dir / SETTINGS).read_text(encoding="utf-8"))
    name, workbook, screenshots = settings["example"], Path(settings["workbook"]), Path(settings["screenshots"])
    project_dir = run_dir / "project"
    project_dir.mkdir(exist_ok=True)
    print(f"\n=== {name}: {run_dir}" + (" (resumed)" if action else ""), file=sys.stderr)
    prices = load_prices()
    meter = (BudgetMeter(prices, settings.get("budget"), saved_run_dir(project_dir) / "spend.json", prices.currency)
             if prices.known else None)
    if settings.get("budget") is not None and meter is None:
        raise SystemExit("A budget needs the model's prices: set T2PBI_PRICE_* in .env.")
    with (run_dir / "live.log").open("a" if action else "w", encoding="utf-8") as log_file:
        live = LiveLog(stream=_Tee(sys.stderr, log_file), max_round_steps=MigrationContext.max_round_steps)
        events = saved_run_dir(project_dir) / "events.jsonl"  # the live record the supervisor UI reads
        if action is None:
            events.unlink(missing_ok=True)
        with control.Heartbeat(project_dir, "run_example") as heartbeat, RunRecorder(events=events) as recorder:
            context = MigrationContext(
                chat_model=chat, refine=True, use_packaged_data=True,
                reference_images=str(screenshots) if screenshots.is_dir() else None,
                callbacks=(live, recorder), pausable=True, budget_meter=meter,
            )
            result = migrate(workbook, project_dir, context) if action is None else resume(project_dir, context, action)
            heartbeat.exit_code = 3 if result.paused else 0
    started = datetime.fromisoformat(settings["started"])

    config = load_azure_openai_config()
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
        "paused": result.paused, "spending": meter.report() if meter else None,
    }
    (run_dir / "run_stats.json").write_text(json.dumps({"run": meta, **summary}, indent=2, default=str), encoding="utf-8")
    (run_dir / "README.md").write_text(_readme(meta, summary, result, project_dir), encoding="utf-8")
    return health_console(name, summary)


def _export_builds(pbip: Path | None, builds: Path) -> dict[str, str]:
    """The first-pass build (the project's first commit) and the build the run ends on (its last)."""

    if pbip is None:
        return {}
    shutil.rmtree(builds, ignore_errors=True)  # a resumed run's builds replace the earlier ones
    workspace = Workspace(pbip)
    try:
        log = workspace.log()  # newest first
    except WorkspaceError:  # no refinement: no history, the project is the first pass
        shutil.copytree(pbip.parent, builds / "first-pass", dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".git", ".refine", ".t2pbi", "data", "*.md", "problems.*"))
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
    paused = meta.get("paused")
    if paused:
        run = Path(project_dir).parent
        lines += [(f"**The run is paused: {paused['detail']}** It goes on with `{paused['resume_to']}`; its work "
                   "so far is saved."), "",
                  f"- Carry on: `python scripts/run_example.py --resume {run} --add-budget <amount>`",
                  f"- End it: `python scripts/run_example.py --resume {run} --finish`", ""]
    spending = meta.get("spending")
    if spending:
        budget = f"{spending['budget']:.2f}" if spending["budget"] is not None else "no budget"
        lines += [(f"**Spent on the LLM, every session of the run:** {spending['spent']:.2f} {spending['currency']} "
                   f"({budget}), {spending['calls']} model call(s); by step in `project/.t2pbi/spend.json`."), ""]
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
