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
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from t2pbi.desktop.refusal import DesktopRefusal
from t2pbi.ingest.extracts import ExportedTable
from t2pbi.ir.powerbi_ir import PBIModel, PBIReportPage
from t2pbi.ir.tableau_ir import TableauCalculatedField, TableauWorkbook
from t2pbi.llm.breaker import LLMBreaker
from t2pbi.mapping.report import MigrationIssue
from t2pbi.observe.budget import BudgetMeter
from t2pbi.refine.pictures import PageShot
from t2pbi.refine.problems import Problem, RoundOutcome


class Pause(BaseModel):
    """A run paused (``nodes.pause``): why, where it picks up, where it ends if told to finish,
    what it had spent, and what the user decided."""

    reason: Literal["budget", "llm_lost", "asked"]  # "asked": the user asked for a pause (t2pbi.control)
    detail: str
    resume_to: str  # the node the run continues with
    finish_to: str  # the node it ends through
    spent: float | None = None
    budget: float | None = None
    round: int = 0
    decision: str | None = None  # "continue", "continue, +3.00 USD", "finish"


class Recovery(BaseModel):
    """A run that was cut off mid-step (a crash, a reboot, Ctrl+C), recovered (``nodes.recover``):
    the step it was in, where it goes on, and what was repaired."""

    interrupted: str
    pending: bool = True  # set by ``resume`` until ``recover`` has run
    resume_to: str = ""
    restored: str | None = None  # the files' snapshot put back
    closed_desktop: bool = False


class Extension(BaseModel):
    """More rounds for a run that had finished (``t2pbi resume --more-rounds N``; the owner's
    request, 2026-12-15), taken up by ``nodes.extend_refine``: how many, after which round, and
    the commit that kept the project's changes made after it ended (none if there were none)."""

    rounds: int
    after_round: int
    pending: bool = True  # set by ``resume`` until ``extend_refine`` has run
    kept: str | None = None
    retried: list[str] = Field(default_factory=list)  # problems set aside that its rounds took up again
    # The problems the user picked for its rounds: they work on these only, and end once none is
    # open (the owner's decision, 2026-12-15). None picked: the open ones first, then the ones set
    # aside.
    problems: list[str] = Field(default_factory=list)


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
    # What Desktop found wrong with the project it was last given: "(project)::opens in Desktop"
    # when it refused it, else its engine's findings ("(model)::validator: engine: ..." -> detail).
    model_facts: dict[str, str] = Field(default_factory=dict)

    # Refinement (only with MigrationContext.refine).
    # prepare_workspace: the project's git baseline commit, and the user's Tableau screenshots per
    # page name (pages without any aren't judged).
    refine_baseline: str | None = None
    references: dict[str, list[str]] = Field(default_factory=dict)
    # assess, then judge_pages: what the latest assessment found (refine.problems; judge_pages adds
    # the judge's findings), and which sources it could measure (derived, validator, model, desktop;
    # with Desktop open also engine, data, judge). ``unmeasured``: keys, or key prefixes
    # ("<page>::judge:"), of judge problems that weren't measured again (a page due to be judged
    # that couldn't be, an earlier finding the judge didn't answer), which reconcile carries over
    # as they were.
    findings: list[Problem] = Field(default_factory=list)
    measured: list[str] = Field(default_factory=list)
    unmeasured: list[str] = Field(default_factory=list)
    # assess: the slow visuals of the pages it captured, "<page>::visual '<name>'" -> how long its
    # query took in Desktop's model engine (or that it was still loading); kept for pages a round
    # didn't capture again. Context for the agent.
    load_times: dict[str, str] = Field(default_factory=dict)
    # fix_layout and assess: how many groups each visual shows (about the rows of a table),
    # "<page>::<visual name>" -> count (t2pbi.fidelity.data); kept for pages not queried again.
    # The layout checks size tables by it; the judge is told which visuals have data.
    data_counts: dict[str, int] = Field(default_factory=dict)
    # fix_layout (refinement): the layout stage. ``layout_seen``: page -> the hash of its files when
    # the stage last looked at it (a page whose files changed since is due again).
    # ``layout_findings``: what it couldn't fix with layout alone, "<page>::layout-left: ..." ->
    # (severity, note); ``layout_looked``: the pages it finished looking at; both count only in the
    # assessment of ``layout_round``, the round it last ran in, so they never come back stale.
    layout_seen: dict[str, str] = Field(default_factory=dict)
    layout_findings: dict[str, tuple[int, str]] = Field(default_factory=dict)
    layout_looked: list[str] = Field(default_factory=list)
    layout_round: int | None = None
    # prepare_workspace: each visual's box as the first pass placed it (its Tableau zone),
    # "<page>::<visual name>" -> (x, y, width, height): the layout checks' baseline for overlaps.
    layout_reference: dict[str, tuple[float, float, float, float]] = Field(default_factory=dict)
    # fix_layout: Desktop shows older report files than the project's (its last reload failed):
    # it is reopened before the assessment. sync_desktop clears it.
    desktop_stale: bool = False
    # assess -> judge_pages: the pages captured for the judge in this assessment, page -> its
    # capture (empty when none was).
    shots: dict[str, PageShot] = Field(default_factory=dict)
    # judge_pages: the judge's latest score per page, and its reading of what each page is for
    # (the Tableau page's analytical intent); kept for pages a round didn't change. The intent
    # goes to the agent's evidence and to the judge's next look at the page.
    judge_scores: dict[str, int] = Field(default_factory=dict)
    intents: dict[str, str] = Field(default_factory=dict)
    # reconcile: the issue list with each problem's history (open, resolved, parked), and every
    # round so far (round 0 is the first assessment).
    problems: list[Problem] = Field(default_factory=list)
    rounds: list[RoundOutcome] = Field(default_factory=list)
    # plan_round -> fix_round: the round, its targets (problem keys, most severe first), the agent's
    # account, the targets it skipped with a reason (key -> why), and its report on each target
    # (key -> (FIXED | TRIED | SKIPPED, what it said)), which reconcile keeps with the round.
    round: int = 0
    round_targets: list[str] = Field(default_factory=list)
    agent_summary: str = ""
    agent_error: str | None = None
    round_skipped: dict[str, str] = Field(default_factory=dict)
    round_said: dict[str, tuple[str, str]] = Field(default_factory=dict)
    # finalize_refine: the round the project ends on (the latest that opens and validates).
    final_round: int | None = None

    # pause: the run's latest pause (its budget spent, or the LLM stopped answering), and every
    # pause with what the user decided. A run pauses only when it can be resumed
    # (MigrationContext.pausable).
    pause: Pause | None = None
    pauses: list[Pause] = Field(default_factory=list)
    # recover: a run cut off mid-step and resumed (``t2pbi resume``): the latest recovery, and
    # every one. ``files_at``: the project's files as the last finished step left them (a commit,
    # or a snapshot that no branch points to: Workspace.snapshot), which recovery puts back.
    recover: Recovery | None = None
    recoveries: list[Recovery] = Field(default_factory=list)
    files_at: str | None = None
    # extend_refine: more rounds asked of a run that had finished, the latest and every one. An
    # extended run works on the open problems first, then retries the ones set aside.
    extend: Extension | None = None
    extensions: list[Extension] = Field(default_factory=list)

    # Every node may append; the reducer concatenates instead of overwriting.
    # stop_without_llm (first pass) or finalize_refine (refinement): why the run stopped, when the
    # LLM stopped answering (MigrationContext.llm_breaker) and the run can't pause. None: it didn't.
    llm_stopped: str | None = None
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
    # Rounds of refinement: problems the agent gets per round (the most severe), rounds at most
    # (a fixed budget; rounds aren't scored, and the project ends on the latest build that opens
    # and validates), rounds a problem is targeted before it is set aside, and model calls per round.
    round_size: int = 5
    max_rounds: int = 5
    max_attempts: int = 2
    max_round_steps: int = 60
    # Times one round may open the project in Desktop to test it (about 40 s each): while Desktop
    # refuses the project, that is the agent's only way to see whether a change helps.
    max_desktop_probes: int = 4
    # Seconds a page's own visuals may take to load in Desktop, from its first draw, before the
    # judge's capture is taken anyway (and the judge told which visuals were still loading).
    max_page_wait: float = 180.0
    # The layout stage, per page it looks at: model calls, and looks at the page drawn in Desktop.
    max_layout_steps: int = 30
    max_layout_looks: int = 5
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
    # Watches every model call of the run; trips after calls in a row that got no answer, and the
    # routers then take the llm_lost route: an LLM that stops answering stops the run
    # (t2pbi.llm.breaker). migrate() puts it first among the callbacks. One per run.
    llm_breaker: LLMBreaker = field(default_factory=LLMBreaker)
    # The run is saved as it goes (a checkpointer: t2pbi.graph.checkpoint), so it can pause and
    # resume: an LLM that stops answering, or a budget spent, pauses it (the owner's decisions,
    # 2026-12-14). The CLI's runs always are; without it (tests, offline scoring) an LLM that
    # stops answering stops the run, as before.
    pausable: bool = False
    # What the run spends, priced, and its budget (t2pbi.observe.budget); None: not watched. The
    # budget is checked between steps: a round in progress finishes, then the run pauses.
    budget_meter: BudgetMeter | None = None
