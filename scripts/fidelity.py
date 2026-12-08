"""Score how faithfully t2pbi migrates the sample workbooks.

    python scripts/fidelity.py                    # structural only: fast, no Desktop, as in CI
    python scripts/fidelity.py Book1 --render     # + numbers and pictures through Power BI Desktop
    python scripts/fidelity.py Book1 --render --llm   # migrate with the LLM too (DAX translation)
    python scripts/fidelity.py Book1 --refine         # + the refinement agent; scores what it kept
    python scripts/fidelity.py --local                # the local corpus, derived checks only
    python scripts/fidelity.py --local --render hr_attrition --llm   # + Desktop evidence, one workbook

Migrates each workbook through the normal graph (``migrate()``), then scores the emitted project:

- structural — pages, visual types, field bindings, against ``samples/<name>/expected.toml``;
- numeric (``--render``) — the visuals' values, queried in Power BI Desktop, against Tableau's
  numbers in the same file, and which visuals have no data at all (``t2pbi.fidelity.data``);
- visual (``--render``, needs Azure OpenAI) — each page's Desktop screenshot judged by the model
  against the Tableau screenshots in ``samples/<name>/screenshots/``, told the data facts; sheets
  without any are skipped, and so are pages that never stop changing (``t2pbi.desktop.capture``).

``--local`` scores a corpus instead: every workbook under ``samples/local/<name>/`` (third-party
workbooks, gitignored), which has no hand-written oracle. Each is migrated with both validators on
and scored against the checks derived from the workbook itself; the summary groups the failures
by kind across the corpus, so it shows where t2pbi falls short most often. Workbook names limit
it to those folders. Each workbook gets an evidence folder, ``<out>/local/<name>/``
(``t2pbi.fidelity.corpus``); with ``--render`` it also holds the Desktop status, the visuals
without data and a settled capture of every page, unjudged: they're for reading next to the
Tableau screenshots in ``samples/local/<name>/screenshots/``. Always the first pass alone.

Writes ``<out>/fidelity.json`` and prints the scores. This is an evaluator, not a second migration
runner. Exit code 1 only on structural regressions (the CI-checked layer); numeric and visual
results are reported, not gated.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from t2pbi.config import load_env_file
from t2pbi.fidelity import load_expectations, read_project, score_structural
from t2pbi.fidelity.derived import derive_expectations
from t2pbi.fidelity.references import match_screenshots
from t2pbi.graph import MigrationContext, migrate
from t2pbi.ingest import load_workbook
from t2pbi.llm import NoAnswerChat, build_chat_model, check_available
from t2pbi.observe import LiveLog
from t2pbi.observe.phoenix import enable_phoenix
from t2pbi.parse import parse_workbook

_ROOT = Path(__file__).resolve().parents[1]
_SAMPLES = _ROOT / "samples"  # one folder per workbook: <name>.twb, expected.toml, screenshots/


def main(argv: list[str] | None = None) -> int:
    load_env_file()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("workbooks", nargs="*", help="Workbook names (default: all with expectations).")
    parser.add_argument("--out", default=str(_ROOT / "out" / "fidelity"), help="Output folder.")
    parser.add_argument("--llm", action="store_true", help="Migrate with the configured LLM (default: none).")
    parser.add_argument(
        "--render", action="store_true",
        help="Also check numbers and pictures in Power BI Desktop (Windows; needs the tools and Desktop).",
    )
    parser.add_argument(
        "--refine", action="store_true",
        help="Migrate with refinement (implies --llm): the agent fixes pages, then the result is scored.",
    )
    parser.add_argument(
        "--quiet", action="store_true",
        help="Don't print the live log (each step, and the agent's model and tool calls) to stderr.",
    )
    parser.add_argument(
        "--local", nargs="?", const=str(_SAMPLES / "local"), metavar="DIR",
        help="Score the local corpus (default samples/local): derived checks and validator errors only.",
    )
    parser.add_argument(
        "--derived", action="store_true",
        help="Also score against expectations derived from the workbook itself (what the agent sees).",
    )
    args = parser.parse_args(argv)

    names = args.workbooks or sorted(p.parent.name for p in _SAMPLES.glob("*/expected.toml"))
    args.llm = args.llm or args.refine
    # Without --llm, a stand-in that never answers: offline, and identical on every run.
    chat = build_chat_model() if (args.llm or args.render) else NoAnswerChat()
    if args.llm and chat is None:
        print("--llm given but no Azure OpenAI configured (T2PBI_AZURE_OPENAI_*).", file=sys.stderr)
        return 2
    problem = check_available(chat) if chat is not None and (args.llm or args.render) else None
    if problem is not None:
        print(f"Azure OpenAI didn't answer a test call: {problem.rstrip('.')}.", file=sys.stderr)
        return 2

    enable_phoenix()  # traces to a local Phoenix, if T2PBI_PHOENIX=true
    live = () if args.quiet else (LiveLog(max_round_steps=MigrationContext.max_round_steps),)
    out_root = Path(args.out)
    if args.local:
        if args.refine:
            print("--local scores the first pass only; --refine isn't allowed with it.", file=sys.stderr)
            return 2
        return _score_corpus(Path(args.local), out_root, chat, live, args.workbooks, args.render)
    report: dict = {}
    regressions = 0
    for name in names:
        expected = load_expectations(_SAMPLES / name / "expected.toml")
        project_dir = out_root / name
        references = _SAMPLES / name / "screenshots"
        result = migrate(
            _SAMPLES / name / expected.workbook,
            project_dir,
            MigrationContext(
                chat_model=chat if args.llm else NoAnswerChat(),
                run_output_validation=args.refine,  # refinement runs after validation
                refine=args.refine,
                reference_images=str(references) if references.is_dir() else None,
                use_packaged_data=True,  # an evaluator renders with the data the workbook carries
                callbacks=live,
            ),
        )
        if result.stopped is not None:  # the LLM stopped answering: nothing more can be scored
            print(f"{name}: stopped, the LLM isn't answering: {result.stopped}", file=sys.stderr)
            return 2
        if args.refine:
            print(f"\n{name}: refinement")
            for issue in result.report.issues:
                if issue.stage == "refine":
                    print(f"  [{issue.object_name}] {issue.message}" + (f" ({issue.detail})" if issue.detail else ""))
        project = read_project(project_dir)
        structural = score_structural(expected, project)
        # A known gap that passes ("fixed") fails the first-pass ratchet, so the expectations get
        # updated; after refinement, fixing known gaps is the point.
        flagged = ("fail",) if args.refine else ("fail", "fixed")
        regressions += sum(r.outcome in flagged for r in structural)
        report[name] = {"structural": _summarize(structural)}
        _print_checks(f"{name}: structural fidelity", structural)

        if args.derived:
            workbook = parse_workbook(load_workbook(_SAMPLES / name / expected.workbook))
            derived = score_structural(derive_expectations(workbook, expected.workbook), project)
            report[name]["derived"] = _summarize(derived)
            _print_checks(f"{name}: structural fidelity, derived expectations (no oracle)", derived)

        if args.render:
            numeric, facts, verdicts = asyncio.run(
                _render(name, expected, project, result.pbip_path, out_root / f"{name}-render", chat)
            )
            report[name]["numeric"] = _summarize(numeric)
            report[name]["data"] = [asdict(f) for f in facts]
            report[name]["visual"] = [asdict(v) for v in verdicts]
            _print_checks(f"{name}: numeric fidelity (Desktop)", numeric)
            print(f"\n{name}: visuals without data (Desktop): {len(facts)}")
            for fact in facts:
                print(f"  [{fact.page}] {fact.detail}")
            _print_verdicts(f"{name}: visual fidelity (LLM judge)", verdicts)

    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / "fidelity.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nWrote {out_root / 'fidelity.json'}")
    return 1 if regressions else 0


async def _render(name, expected, project, pbip_path, work_dir: Path, chat):
    """Open the project in Desktop: query the numbers and which visuals have no data, screenshot
    the pages once each stops changing, then judge them (told the data facts). A page that never
    stops changing isn't judged."""

    from t2pbi.desktop.session import desktop_session
    from t2pbi.fidelity.data import data_facts
    from t2pbi.fidelity.numeric import score_numeric
    from t2pbi.fidelity.visual import VisualVerdict, judge_sheet

    async with desktop_session(Path(pbip_path)) as desktop:
        numeric = await score_numeric(expected, project, desktop.query)
        facts = await data_facts(project, desktop.query)
        shots = desktop.screenshot_pages(work_dir / "powerbi")

    references = match_screenshots(_SAMPLES / name / "screenshots", [sheet.name for sheet in expected.sheets])
    verdicts = []
    for sheet in expected.sheets:
        reference = references.images.get(sheet.name)
        shot = shots.get(sheet.page_name)
        if chat is None or reference is None or shot is None:
            if chat is None:
                why = "no Azure OpenAI configured"
            elif sheet.name in references.ambiguous:
                why = f"several screenshot folders match it ({', '.join(references.ambiguous[sheet.name])})"
            elif reference is None:
                why = f"no Tableau screenshots in samples/{name}/screenshots/"
            else:
                why = "no Power BI page to screenshot"
            verdicts.append(VisualVerdict(sheet=sheet.name, reference="", error=f"skipped: {why}"))
            continue
        if not shot.settled:
            verdicts.append(VisualVerdict(sheet=sheet.name, reference="", error=f"skipped: {shot.reason}"))
            continue
        page_facts = [f.detail for f in facts if f.page == sheet.page_name]
        verdicts.append(judge_sheet(chat, sheet, reference, shot.path, page_facts, shot.loading))
    return numeric, facts, verdicts


def _score_corpus(root: Path, out_root: Path, chat, live, names: list[str], render: bool) -> int:
    """Derived checks and remaining errors for every workbook under ``root/<name>/`` (or the
    ``names`` given), each with an evidence folder (``t2pbi.fidelity.corpus``); ``render`` also
    opens each in Desktop for its data facts and page captures."""

    import re

    from t2pbi.fidelity import corpus

    report: dict = {}
    kinds: Counter = Counter()
    passed = total = errors = 0
    # Folders starting with "_" (incoming downloads, set-aside duplicates) aren't corpus workbooks.
    folders = sorted(
        p for p in root.iterdir() if p.is_dir() and not p.name.startswith("_") and (not names or p.name in names)
    )
    missing = sorted(set(names) - {p.name for p in folders})
    if missing:
        print(f"No such corpus workbook(s) under {root}: {', '.join(missing)}", file=sys.stderr)
        return 2
    print(f"  {'workbook':28} {'sheets':>6} {'pages':>5} {'derived':>9} {'errors':>6}"
          + (f" {'opened':>6} {'no-data':>7} {'unsettled':>9}" if render else ""))
    for folder in folders:
        book = next(iter(sorted(folder.glob("*.twbx")) + sorted(folder.glob("*.twb"))), None)
        if book is None:
            continue
        evidence = out_root / "local" / folder.name
        project_dir = evidence / "project"
        # First pass only, validators on, the packaged extract as data (corpus.first_pass_context).
        try:
            result = migrate(book, project_dir, corpus.first_pass_context(chat, live))
        except Exception as exc:  # noqa: BLE001 - a crash is the worst finding, not the end of the run
            crash = corpus.record_crash(evidence, exc)
            report[folder.name] = {"crash": crash}
            errors += 1
            kinds["crash"] += 1
            print(f"  {folder.name[:28]:28} CRASHED: {crash['error'][:150]}")
            continue
        if result.stopped is not None:  # the LLM stopped answering: nothing more can be scored
            print(f"  {folder.name[:28]:28} STOPPED: the LLM isn't answering: {result.stopped}", file=sys.stderr)
            return 2
        corpus.assert_first_pass_only(result)
        workbook = parse_workbook(load_workbook(book))
        expected = derive_expectations(workbook, book.name)
        project = read_project(project_dir)
        results = score_structural(expected, project)
        corpus.write_evidence(evidence, result, results, expected, folder / "screenshots")
        ok = sum(r.passed for r in results)
        failing = Counter(re.sub(r"\[.*\]", "[...]", r.check) for r in results if not r.passed)
        kinds.update(failing)
        passed, total, errors = passed + ok, total + len(results), errors + len(result.errors)
        report[folder.name] = {"derived": _summarize(results), "errors": result.errors, "evidence": str(evidence)}
        line = (f"  {folder.name[:28]:28} {len(workbook.worksheets):>6} {len(project.pages):>5} "
                f"{ok:>4}/{len(results):<4} {len(result.errors):>6}")
        if render:
            status, facts, captures = asyncio.run(corpus.render_evidence(evidence, result.pbip_path, project))
            corpus.write_pages(evidence, expected, folder / "screenshots", captures)
            unsettled = sum(not c.settled for c in captures.values())
            report[folder.name]["desktop"] = status
            report[folder.name]["data"] = [asdict(f) for f in facts]
            opened = "yes" if status["opened"] and status["refreshed"] else ("nodata" if status["opened"] else "NO")
            line += f" {opened:>6} {len(facts):>7} {unsettled:>9}"
        print(line)
    print(f"  {'TOTAL':28} {'':>6} {'':>5} {passed:>4}/{total:<4} {errors:>6}   "
          f"score {passed / total:.0%}" if total else "  (no workbooks)")
    print("\nFailing checks by kind, across the corpus:")
    for kind, n in kinds.most_common():
        print(f"  {n:5}  {kind}")
    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / "fidelity-local.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nWrote {out_root / 'fidelity-local.json'}")
    return 0


def _summarize(results) -> dict:
    sheets: dict[str, dict] = {}
    for r in results:
        sheet = sheets.setdefault(r.sheet, {"passed": 0, "total": 0, "checks": []})
        sheet["total"] += 1
        sheet["passed"] += r.passed
        sheet["checks"].append(
            {"check": r.check, "outcome": r.outcome, "detail": r.detail, "known_gap": r.known_gap}
        )
    total = len(results)
    passed = sum(r.passed for r in results)
    return {"passed": passed, "total": total, "score": round(passed / total, 3) if total else None, "sheets": sheets}


def _print_checks(title: str, results) -> None:
    print(f"\n{title}")
    if not results:
        print("  (no checks)")
        return
    print(f"  {'sheet':34} {'passed':>8}  known gaps / problems")
    by_sheet: dict[str, list] = {}
    for r in results:
        by_sheet.setdefault(r.sheet, []).append(r)
    for sheet, rs in by_sheet.items():
        passed = sum(r.passed for r in rs)
        counts = Counter(r.outcome for r in rs)
        flags = ", ".join(f"{n} {k}" for k, n in counts.items() if k != "pass")
        print(f"  {sheet[:34]:34} {passed:>3}/{len(rs):<4}  {flags}")
        for r in rs:
            # Derived checks have no known gaps, so every failure prints: that's the work list.
            if r.outcome in ("fail", "fixed") or (r.outcome == "gap" and "value[" in r.check):
                print(f"      {r.outcome.upper()}: {r.check} — {r.detail or r.known_gap}")
    total = len(results)
    passed = sum(r.passed for r in results)
    print(f"  {'TOTAL':34} {passed:>3}/{total:<4}  score {passed / total:.0%}")


def _print_verdicts(title: str, verdicts) -> None:
    print(f"\n{title}")
    for v in verdicts:
        if v.error:
            print(f"  {v.sheet[:34]:34}   —    {v.error}")
            continue
        mismatches = ", ".join(v.mismatches) or "none"
        print(f"  {v.sheet[:34]:34} {v.score if v.score is not None else '?':>3}/10  mismatches: {mismatches}")
        print(f"      {v.summary}")
    scored = [v.score for v in verdicts if v.score is not None]
    if scored:
        print(f"  {'AVERAGE':34} {sum(scored) / len(scored):>5.1f}/10")


if __name__ == "__main__":
    sys.exit(main())
