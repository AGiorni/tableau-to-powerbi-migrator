"""What flows through the migration graph, and what the graph runs with.

Two deliberately separate things:

- :class:`MigrationState` is **data**: inputs, the intermediate representations each node
  produces, and the issues found along the way. Nodes read it and return partial updates; they
  never mutate it in place. Everything in it is a plain Pydantic value, so any step can be
  checkpointed, inspected, or replayed.
- :class:`MigrationContext` is **dependencies and settings** for one run: the chat model, which
  optional gates to run, retry budgets. It is injected into nodes and routers via LangGraph's
  ``Runtime`` and is never stored in the state.
"""

from __future__ import annotations

import operator
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from t2pbi.desktop.refusal import DesktopRefusal
from t2pbi.ingest.extracts import ExportedTable
from t2pbi.ir.powerbi_ir import PBIModel, PBIReportPage
from t2pbi.ir.tableau_ir import TableauCalculatedField, TableauWorkbook
from t2pbi.mapping.report import MigrationIssue
from t2pbi.refine.worklist import RefineOutcome, WorkItem


class MigrationState(BaseModel):
    """The graph state. Fields are listed in the order nodes produce them."""

    # Inputs.
    input_path: str
    out_dir: str

    # ingest
    workbook: TableauWorkbook | None = None

    # map_model; measures are refined by the expression loop.
    model: PBIModel | None = None

    # Expression loop. Calculated fields still without accepted DAX, keyed "<table>::<measure>".
    pending_expressions: dict[str, TableauCalculatedField] = Field(default_factory=dict)
    # Latest LLM answer per pending key (None = no usable answer); consumed by validation.
    dax_candidates: dict[str, str | None] = Field(default_factory=dict)
    # Why the model call itself failed on the latest pass (e.g. a 400 from the provider), per key.
    provider_errors: dict[str, str] = Field(default_factory=dict)
    # Why each pending key's last candidate was rejected; sent back to the LLM on repair.
    dax_feedback: dict[str, list[str]] = Field(default_factory=dict)
    # Completed translate passes, compared with MigrationContext.max_translation_attempts.
    translation_attempts: int = 0
    # The calculations the first pass couldn't translate (left BLANK()), "<table>::<name>" ->
    # "measure" or "column": refinement measures whether each still is.
    untranslated: dict[str, str] = Field(default_factory=dict)

    # map_visuals
    pages: list[PBIReportPage] = Field(default_factory=list)

    # unpack_extracts (opt-in, MigrationContext.use_packaged_data): the data a .twbx carries,
    # written as CSV (datasource name -> extract table name -> file, header, rows). map_model reads
    # these instead of the workbook's own connections.
    extracts: dict[str, dict[str, ExportedTable]] = Field(default_factory=dict)

    # assemble
    pbip_path: str | None = None

    # open_desktop, then sync_desktop: Power BI Desktop on the project. Every run proves the
    # project opens in it. Status: "open" (desktop_pid shows it), "refused" (Desktop wouldn't load
    # these files: a fact about the project, with desktop_refusal saying why) or "unavailable"
    # (Desktop couldn't be used on this machine: the project isn't verified).
    desktop_status: Literal["open", "refused", "unavailable"] | None = None
    desktop_pid: int | None = None
    desktop_refusal: DesktopRefusal | None = None
    # The fingerprints of the model and the report Desktop was given (Desktop reloads the report
    # from disk, never the model, so a model change means reopening it), and what Desktop found
    # wrong with that project: "(project)::opens in Desktop" when it refused it, else its engine's
    # findings ("(model)::validator: engine: ..." -> detail).
    desktop_model: str | None = None
    desktop_report: str | None = None
    model_facts: dict[str, str] = Field(default_factory=dict)

    # Refinement (only with MigrationContext.refine).
    # prepare_workspace: the project's git baseline commit, and the user's Tableau screenshots per
    # page name (pages without any aren't judged).
    refine_baseline: str | None = None
    references: dict[str, list[str]] = Field(default_factory=dict)
    # assess, then kept current by review_item: what's still to work on (one item per page, or the
    # project itself while Desktop refuses it), the failing derived checks and validator errors
    # ("<page>::<check>" -> detail; a validator error's check starts "validator: ") and the
    # judge's score per page.
    work_items: list[WorkItem] = Field(default_factory=list)
    failing_checks: dict[str, str] = Field(default_factory=dict)
    failing_at_start: int = 0
    page_scores: dict[str, int] = Field(default_factory=dict)
    # pick_item -> fix_item -> review_item: the page being worked on and the agent's account of it.
    current_item: WorkItem | None = None
    agent_summary: str = ""
    agent_error: str | None = None
    # Items picked so far (retries included), compared with MigrationContext.max_refine_items.
    refine_picks: int = 0
    refine_log: list[RefineOutcome] = Field(default_factory=list)

    # Every node may append; the reducer concatenates instead of overwriting.
    issues: Annotated[list[MigrationIssue], operator.add] = Field(default_factory=list)


@dataclass(frozen=True)
class MigrationContext:
    """Per-run dependencies and settings, injected as ``runtime.context``."""

    # The LangChain chat model (Azure OpenAI). Required: t2pbi is an agentic accelerator and every
    # run uses the LLM. Its failures degrade (a calculation stays BLANK(), a sheet is skipped) and
    # are reported. Tests and offline scoring pass t2pbi.llm.NoAnswerChat, which never answers.
    chat_model: Any
    # Run the validators over the written project: TMDL (TOM) and PBIR (powerbi-report-author).
    # Both are required: the CLI won't start without them and always validates. Off only in tests
    # and offline scoring, to keep them fast; not a user-facing switch. A tool that doesn't run
    # anyway (a library caller without it) is reported as a warning: the project wasn't validated.
    run_output_validation: bool = True
    # Translate passes per calculated field: the first attempt plus repairs.
    max_translation_attempts: int = 2
    # After validation, let the refinement agent fix what the first pass got wrong (needs
    # validation and Power BI Desktop on). Off by default.
    refine: bool = False
    # Agent runs in one refinement (a retry of a refused page counts), and model calls per run.
    max_refine_items: int = 10
    max_agent_steps: int = 25
    # Times one agent run may open the project in Desktop to test it (about 40 s each): while
    # Desktop refuses the project, that is the agent's only way to see whether a change helps.
    max_desktop_probes: int = 4
    # Open the project in Power BI Desktop after validation: every run proves the project opens,
    # with its data loaded and its measures checked by the engine. Required: the CLI won't start
    # without Desktop's tools and always opens it. Off only in tests and offline scoring (no
    # Desktop there); refinement needs it, so ingest refuses refine without it.
    use_desktop: bool = True
    # The user's Tableau screenshots: one subfolder per sheet, named after it, with one or more
    # images (t2pbi.fidelity.references). Only pages with some are compared with a picture.
    reference_images: str | None = None
    # Load a packaged workbook's (.twbx) data from its extract, unpacked to CSV in the output
    # folder, instead of the workbook's own connections. Off by default: a migration keeps the
    # live source, so the report refreshes from the client's database. On for development (the
    # local corpus has no reachable sources) and for a preview when the source can't be reached.
    use_packaged_data: bool = False
    # LangChain callback handlers that watch the run (t2pbi.observe.LiveLog for the live log);
    # migrate() passes them to the graph, which hands them every node's events.
    callbacks: tuple[Any, ...] = ()
