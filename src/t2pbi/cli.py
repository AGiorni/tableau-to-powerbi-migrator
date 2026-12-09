"""Command-line interface for t2pbi."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from t2pbi.config import load_env_file
from t2pbi.desktop import missing_desktop
from t2pbi.graph import MigrationContext, migrate
from t2pbi.llm import build_chat_model, check_available
from t2pbi.mapping.report import IssueSeverity
from t2pbi.observe import LiveLog
from t2pbi.observe.phoenix import enable_phoenix
from t2pbi.validate import missing_validators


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
        "--quiet",
        action="store_true",
        help="Don't print the live log (each step, and the agent's model and tool calls) to stderr.",
    )

    args = parser.parse_args(argv)
    return args.handler(args)


def _run_migrate(args: argparse.Namespace) -> int:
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
    chat_model = build_chat_model()
    if chat_model is None:
        print(
            "t2pbi needs an LLM: configure Azure OpenAI (T2PBI_AZURE_OPENAI_ENDPOINT and "
            "T2PBI_AZURE_OPENAI_DEPLOYMENT in .env; see .env.example).",
            file=sys.stderr,
        )
        return 2
    # Configured isn't answering: one tiny call proves it before any work (an LLM that stops
    # answering during the run stops it too: t2pbi.llm.breaker).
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
    context = MigrationContext(
        chat_model=chat_model,
        refine=args.refine,
        reference_images=args.reference_images,
        use_packaged_data=args.use_packaged_data,
        callbacks=() if args.quiet else (LiveLog(max_round_steps=MigrationContext.max_round_steps),),
    )
    result = migrate(args.input, args.out, context)

    if result.pbip_path is not None:
        print(f"Wrote project: {result.pbip_path}")
    warnings = [i for i in result.report.issues if i.severity is IssueSeverity.WARNING]
    print(f"Issues: {len(result.errors)} error(s) remaining, {len(warnings)} warning(s).")
    for error in result.errors[:10]:
        print(f"  {error}")

    if args.report:
        Path(args.report).write_text(
            json.dumps(result.report.model_dump(), indent=2), encoding="utf-8"
        )
        print(f"Report written: {args.report}")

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
