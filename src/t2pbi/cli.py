"""Command-line interface for t2pbi.

A run is saved as it goes in its output folder (``<out>/.t2pbi``), so it can pause and resume:
when it has spent its budget (``--budget``), or when the LLM stops answering, it pauses with what
it has cost so far and exits 3; ``t2pbi resume <out> --add-budget N`` carries it on, ``--finish``
ends it (the owner's decisions, 2026-12-14).

A run can be watched and controlled from outside its process (``t2pbi ui``, the supervisor UI):
it keeps a heartbeat and a live event log in ``<out>/.t2pbi``, and stops or pauses when asked
there (``t2pbi.control``).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from t2pbi import control
from t2pbi.config import load_budget, load_env_file, load_prices
from t2pbi.desktop import bridge, missing_desktop
from t2pbi.graph import MigrationContext, MigrationResult, migrate, resume
from t2pbi.graph.checkpoint import run_dir
from t2pbi.graph.pipeline import RunStatus, check_more_rounds, saved_run, saved_status
from t2pbi.graph.state import MigrationState
from t2pbi.llm import build_chat_model, check_available
from t2pbi.mapping.report import IssueSeverity
from t2pbi.observe import LiveLog
from t2pbi.observe.budget import BudgetMeter
from t2pbi.observe.phoenix import enable_phoenix
from t2pbi.observe.recorder import RunRecorder
from t2pbi.validate import missing_validators

# What a run needs to be resumed: its own settings, written when it starts.
RUN_SETTINGS = "run.json"
SPENDING = "spend.json"
# The run's live event log (t2pbi.observe.recorder), which the supervisor UI reads.
EVENTS = "events.jsonl"
# The CLI's exit code for a run that paused (0 clean, 1 errors left, 2 couldn't do its work).
PAUSED = 3
# ... and for a run stopped with Ctrl+C (the shell's own code for it).
INTERRUPTED = 130


def main(argv: list[str] | None = None) -> int:
    # Local settings first (.env), so the external tools started later inherit them too.
    load_env_file()
    parser = argparse.ArgumentParser(prog="t2pbi", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    migrate_cmd = sub.add_parser("migrate", help="Migrate a Tableau workbook to a .pbip project.")
    migrate_cmd.set_defaults(handler=_run_migrate)
    migrate_cmd.add_argument("input", help="Path to a .twb or .twbx file.")
    migrate_cmd.add_argument("--out", default="out", help="Output directory (default: ./out).")
    migrate_cmd.add_argument(
        "--report",
        help="Optional path to write the migration report as JSON.",
    )
    migrate_cmd.add_argument(
        "--refine",
        action="store_true",
        help="After the first pass, let the refinement agent fix what it got wrong "
        "(needs Azure OpenAI; the project folder becomes a git repository, one commit per fix).",
    )
    migrate_cmd.add_argument(
        "--reference-images",
        metavar="DIR",
        help="With --refine: your Tableau screenshots for the visual judge, one subfolder per "
        "sheet named after it, holding one or more images. Only pages with screenshots are "
        "compared with a picture; without this option, none is (Power BI Desktop still checks the "
        "model and the data).",
    )
    migrate_cmd.add_argument(
        "--use-packaged-data",
        action="store_true",
        help="For a .twbx: load the data packaged in it (its Tableau extract, unpacked to CSV in "
        "<out>/data/) instead of the workbook's own connections. A snapshot that won't refresh from "
        "the source: for previews and testing. Needs pip install -e \".[extract]\".",
    )
    migrate_cmd.add_argument(
        "--budget",
        type=float,
        help="What the run may spend on the LLM, in T2PBI_PRICE_CURRENCY (default: T2PBI_BUDGET; none "
        "if empty). Spent, the run pauses before its next round or translate pass (a round in "
        "progress finishes) and says what it cost. Needs the model's prices (T2PBI_PRICE_*).",
    )
    migrate_cmd.add_argument(
        "--rounds",
        type=int,
        metavar="N",
        help=f"With --refine: at most this many rounds of fixes (default: {MigrationContext.max_rounds}).",
    )
    _quiet(migrate_cmd)

    resume_cmd = sub.add_parser("resume", help="Carry on a run that paused, or end it.")
    resume_cmd.set_defaults(handler=_run_resume)
    resume_cmd.add_argument("out", help="The paused run's output directory.")
    what = resume_cmd.add_mutually_exclusive_group()
    what.add_argument("--add-budget", type=float, metavar="AMOUNT",
                      help="Give the run this much more to spend, and carry it on.")
    what.add_argument("--finish", action="store_true",
                      help="End the run now: the project ends on its latest round that opens and validates.")
    resume_cmd.add_argument("--more-rounds", type=int, metavar="N",
                            help="For a run that finished: N more rounds, from where it ended (with --add-budget "
                                 "to give it more to spend). The open problems first, then the ones set aside.")
    resume_cmd.add_argument("--problem", action="append", default=[], metavar="KEY",
                            help="With --more-rounds: work on this problem only (its key, as in problems.csv); "
                                 "repeat it for several. The rounds end once none is open.")
    _quiet(resume_cmd)

    ui_cmd = sub.add_parser("ui", help="Open the supervisor UI: watch, start, pause, stop and resume runs.")
    ui_cmd.set_defaults(handler=_run_ui)
    ui_cmd.add_argument("--runs", default="out", help="The folder the runs live in (default: ./out).")
    ui_cmd.add_argument("--port", type=int, default=8765, help="The local port (default: 8765).")
    ui_cmd.add_argument("--no-browser", action="store_true", help="Don't open the browser.")

    check_cmd = sub.add_parser("check", help="Say what this machine has and lacks to run t2pbi, and how to get it.")
    check_cmd.set_defaults(handler=_run_check)
    check_cmd.add_argument("--offline", action="store_true", help="Don't make the LLM's test call.")

    args = parser.parse_args(argv)
    return args.handler(args)


def _quiet(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument(
        "--quiet",
        action="store_true",
        help="Don't print the live log (each step, and the agent's model and tool calls) to stderr.",
    )


def _run_migrate(args: argparse.Namespace) -> int:
    budget = args.budget if args.budget is not None else load_budget()
    settings = {"input": str(Path(args.input).resolve()), "out": str(Path(args.out).resolve()), "refine": args.refine,
                "reference_images": args.reference_images, "use_packaged_data": args.use_packaged_data,
                "budget": budget, "rounds": args.rounds, "report": args.report}
    with control.Heartbeat(settings["out"], "migrate") as heartbeat:
        heartbeat.exit_code = _migrate(settings, args.quiet, heartbeat)
    return heartbeat.exit_code


def _migrate(settings: dict, quiet: bool, heartbeat: control.Heartbeat) -> int:
    folder = run_dir(settings["out"])
    folder.mkdir(parents=True, exist_ok=True)
    (folder / EVENTS).unlink(missing_ok=True)  # a new run in this folder starts its record afresh
    recorder = RunRecorder(events=folder / EVENTS)
    context = _context(settings, quiet, fresh=True, recorder=recorder)
    if isinstance(context, int):
        return context
    (folder / RUN_SETTINGS).write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    try:
        with recorder:
            result = migrate(settings["input"], settings["out"], context)
    except KeyboardInterrupt:
        return _stopped(settings, heartbeat)
    return _finish(result, settings)


def _run_resume(args: argparse.Namespace) -> int:
    path = run_dir(args.out) / RUN_SETTINGS
    if not path.is_file():
        print(f"No run to resume in {args.out}: {path} doesn't exist.", file=sys.stderr)
        return 2
    settings = json.loads(path.read_text(encoding="utf-8"))
    with control.Heartbeat(settings["out"], "resume") as heartbeat:
        heartbeat.exit_code = _resume(settings, args, heartbeat)
    return heartbeat.exit_code


def _resume(settings: dict, args: argparse.Namespace, heartbeat: control.Heartbeat) -> int:
    more = args.more_rounds
    if args.problem and more is None:
        print("--problem picks the problems for --more-rounds: give that too.", file=sys.stderr)
        return 2
    if more is not None:
        refused = _more_rounds(settings, more, args.finish, args.problem)
        if refused:
            print(f"Can't add rounds: {refused}", file=sys.stderr)
            return 2
    recorder = RunRecorder(events=run_dir(settings["out"]) / EVENTS)
    context = _context(settings, args.quiet, fresh=False, recorder=recorder)
    if isinstance(context, int):
        return context
    if more is not None:  # the raised round limit, for this run and every later resume (and the UI)
        (run_dir(settings["out"]) / RUN_SETTINGS).write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    status = saved_status(settings["out"])
    if status is RunStatus.NONE:
        print(f"No run to resume in {args.out}: nothing was saved there.", file=sys.stderr)
        return 2
    if status is RunStatus.INTERRUPTED and args.finish:
        print("The run was cut off mid-step, not paused: resume it first (without --finish); it pauses again "
              "at its next round if it is over budget.", file=sys.stderr)
        return 2
    if status is RunStatus.INTERRUPTED:
        print("Recovering a run that was cut off mid-step: the step is done again from its start.", file=sys.stderr)
    if more is not None:
        action: dict = {"action": "more_rounds", "rounds": more, "add_budget": args.add_budget,
                        "problems": list(args.problem)}
    elif args.finish:
        action = {"action": "finish"}
    else:
        action = {"action": "continue", "add_budget": args.add_budget}
    try:
        with recorder:
            result = resume(settings["out"], context, action)
    except KeyboardInterrupt:
        return _stopped(settings, heartbeat)
    return _finish(result, settings)


def _more_rounds(settings: dict, more: int, finish: bool, problems: list[str]) -> str | None:
    """Check that the run in ``settings`` can be given ``more`` rounds, on the ``problems`` picked
    if any, and raise its round limit in ``settings`` to its last round plus ``more``; why not, if
    it can't."""

    if finish:
        return "--more-rounds and --finish ask for opposite things"
    if more < 1:
        return "--more-rounds needs a number of rounds, 1 or more"
    saved = saved_run(settings["out"])
    if saved.status is not RunStatus.FINISHED:
        return ("the run hasn't finished: resume it as it is (it still has its rounds)" if saved.status is not RunStatus.NONE
                else "nothing was saved there")
    state = MigrationState.model_validate(saved.values)
    refused = check_more_rounds(state, problems)
    if refused:
        return refused
    assert state.pbip_path is not None
    if bridge.showing(state.pbip_path):  # most likely the user's own, perhaps with unsaved changes
        return (f"Power BI Desktop has {Path(state.pbip_path).name} open. Close it first (save what you want to "
                "keep): the rounds open their own Desktop and change the project's files.")
    settings["rounds"] = state.round + more  # saved once the run can start (_resume)
    return None


def _stopped(settings: dict, heartbeat: control.Heartbeat) -> int:
    """Ctrl+C, or a stop asked from the UI (``t2pbi.control``): the run is saved up to its last
    finished step."""

    how = "at your request" if heartbeat.stopped_by_request else ""
    print(f"t2pbi stopped{' ' + how if how else ''}. Its work up to the last finished step is saved; carry it on "
          f'with: t2pbi resume "{settings["out"]}"', file=sys.stderr)
    return INTERRUPTED


def _run_ui(args: argparse.Namespace) -> int:
    try:
        from t2pbi.ui.server import serve
    except ImportError as exc:
        print(f"The UI needs its extra packages ({exc.name}): pip install -e \".[ui]\"", file=sys.stderr)
        return 2
    return serve(Path(args.runs), port=args.port, open_browser=not args.no_browser)


def _run_check(args: argparse.Namespace) -> int:
    """Every piece at once (``t2pbi.check``): exit 0 when runs have all they need, else 1."""

    from t2pbi.check import ready, render, run_checks

    checks = run_checks(offline=args.offline)
    print(render(checks))
    return 0 if ready(checks) else 1


def _context(settings: dict, quiet: bool, *, fresh: bool, recorder: RunRecorder | None = None
             ) -> MigrationContext | int:
    """The run's context, from its settings; an exit code when it can't run."""

    # Every written project is validated (TMDL with TOM, PBIR with powerbi-report-author) and
    # opened in Power BI Desktop, so the validators and Desktop's tools are required, as the LLM is.
    missing = missing_validators()
    if missing:
        print("t2pbi needs its validators; install " + "; and ".join(missing) + ".", file=sys.stderr)
        return 2
    missing = missing_desktop()
    if missing:
        print("t2pbi opens every project in Power BI Desktop; it needs " + "; and ".join(missing) + ".", file=sys.stderr)
        return 2
    prices = load_prices()
    meter = None
    spend = run_dir(settings["out"]) / SPENDING
    if settings.get("budget") is not None or (not fresh and spend.is_file()):
        if not prices.known:
            print("A budget needs the model's prices: set T2PBI_PRICE_INPUT, T2PBI_PRICE_CACHED_INPUT and "
                  "T2PBI_PRICE_OUTPUT in .env (see .env.example).", file=sys.stderr)
            return 2
        if fresh:
            spend.unlink(missing_ok=True)  # a new run in this folder starts from nothing
        meter = BudgetMeter(prices, settings.get("budget"), spend, prices.currency)
    elif prices.known:  # no budget: the spending is still counted and kept
        if fresh:
            spend.unlink(missing_ok=True)
        meter = BudgetMeter(prices, None, spend, prices.currency)
    chat_model = build_chat_model()
    if chat_model is None:
        print(
            "t2pbi needs an LLM: configure Azure OpenAI (T2PBI_AZURE_OPENAI_ENDPOINT and "
            "T2PBI_AZURE_OPENAI_DEPLOYMENT in .env; see .env.example).",
            file=sys.stderr,
        )
        return 2
    # Configured isn't answering: one tiny call proves it before any work (an LLM that stops
    # answering during the run pauses it: t2pbi.llm.breaker).
    problem = check_available(chat_model)
    if problem is not None:
        print(
            f"t2pbi needs an LLM, and Azure OpenAI didn't answer a test call: {problem.rstrip('.')}. Check "
            "T2PBI_AZURE_OPENAI_* in .env (endpoint, deployment, key or your Azure sign-in) and the "
            "service's status.",
            file=sys.stderr,
        )
        return 2
    enable_phoenix()  # traces to a local Phoenix, if T2PBI_PHOENIX=true
    live = () if quiet else (LiveLog(max_round_steps=MigrationContext.max_round_steps),)
    return MigrationContext(
        chat_model=chat_model,
        refine=settings["refine"],
        reference_images=settings.get("reference_images"),
        use_packaged_data=settings.get("use_packaged_data", False),
        max_rounds=settings.get("rounds") or MigrationContext.max_rounds,
        callbacks=(*live, *([recorder] if recorder is not None else [])),
        pausable=True,
        budget_meter=meter,
    )


def _finish(result: MigrationResult, settings: dict) -> int:
    """Say how the run ended (or paused), and the exit code."""

    if result.paused is None:
        control.clear_pause_request(settings["out"])  # asked too late: the run ended first
    if result.paused is not None:
        paused = result.paused
        out = settings["out"]
        print(f"t2pbi paused: {paused['detail']}", file=sys.stderr)
        if paused.get("summary"):
            print(paused["summary"], file=sys.stderr)
        print(f"Next: {paused['resume_to']}. Its work so far is saved in {out}.", file=sys.stderr)
        print(f"  carry on:  t2pbi resume \"{out}\" --add-budget <amount>"
              + ("   (or without --add-budget, once the LLM answers again)" if paused["reason"] == "llm_lost" else ""),
              file=sys.stderr)
        print(f"  end it:    t2pbi resume \"{out}\" --finish", file=sys.stderr)
        return PAUSED

    if result.pbip_path is not None:
        print(f"Wrote project: {result.pbip_path}")
    warnings = [i for i in result.report.issues if i.severity is IssueSeverity.WARNING]
    print(f"Issues: {len(result.errors)} error(s) remaining, {len(warnings)} warning(s).")
    for error in result.errors[:10]:
        print(f"  {error}")
    spend = run_dir(settings["out"]) / SPENDING
    if spend.is_file():
        data = json.loads(spend.read_text(encoding="utf-8"))
        print(f"Spent on the LLM: {data['spent']:.2f} {data['currency']} ({data['calls']} model call(s)).")

    if settings.get("report"):
        Path(settings["report"]).write_text(
            json.dumps(result.report.model_dump(), indent=2), encoding="utf-8"
        )
        print(f"Report written: {settings['report']}")

    if result.stopped is not None:
        # The LLM stopped answering: t2pbi couldn't do its work, as without an LLM at all.
        print(
            f"t2pbi stopped: the LLM (Azure OpenAI) isn't answering: {result.stopped}. "
            + ("No project was written." if result.pbip_path is None
               else "Refinement stopped; the project ends on its latest round that opens and validates."),
            file=sys.stderr,
        )
        return 2
    # The project is written either way (a partial migration that opens beats none); the exit
    # code tells a script or CI whether errors remain in it.
    return 1 if result.errors else 0


if __name__ == "__main__":
    sys.exit(main())
