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
from typing import Annotated, Any

from pydantic import BaseModel, Field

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

    # map_visuals
    pages: list[PBIReportPage] = Field(default_factory=list)

    # unpack_extracts (opt-in, MigrationContext.use_packaged_data): the data a .twbx carries,
    # written as CSV (datasource name -> extract table name -> file, header, rows). map_model reads
    # these instead of the workbook's own connections.
    extracts: dict[str, dict[str, ExportedTable]] = Field(default_factory=dict)

    # assemble
    pbip_path: str | None = None

    # Refinement (only with MigrationContext.refine).
    # prepare_workspace: the project's git baseline commit.
    refine_baseline: str | None = None
    # open_desktop: the Power BI Desktop process showing the project (None = no pictures), and the
    # user's Tableau screenshots per page name (pages without any aren't judged).
    desktop_pid: int | None = None
    references: dict[str, list[str]] = Field(default_factory=dict)
    # open_desktop / sync_desktop: the fingerprint of the model Desktop loaded (Desktop reloads the
    # report from disk, never the model, so a model change means reopening it), and what its engine
    # found wrong with that model ("(model)::validator: engine: ..." -> detail).
    desktop_model: str | None = None
    model_facts: dict[str, str] = Field(default_factory=dict)
    # assess, then kept current by review_item: pages still to work on (one item per page), the
    # failing derived checks and validator errors ("<page>::<check>" -> detail; a validator
    # error's check starts "validator: ") and the judge's score per page.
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
    # validation on; Power BI Desktop for the review). Off by default.
    refine: bool = False
    # Agent runs in one refinement (a retry of a refused page counts), and model calls per run.
    max_refine_items: int = 10
    max_agent_steps: int = 25
    # Open Power BI Desktop during refinement: its model engine checks the agent's DAX and finds
    # visuals with no data, and pages with Tableau screenshots are compared with them. Off (or
    # Desktop missing), the review uses the checks alone.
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
