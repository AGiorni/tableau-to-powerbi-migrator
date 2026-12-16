"""Reading a run's folder for the supervisor UI (the owner's decisions, 2026-12-15).

The UI never runs the graph (CLAUDE.md: the graph is the only runner): a run is a ``t2pbi``
process of its own, and everything the UI shows is read from that run's folder:

- ``.t2pbi/checkpoints.sqlite``: the state after the last finished step (``pipeline.saved_run``),
  so the problems, the rounds and a pause's question;
- ``.t2pbi/spend.json``: the money spent, per step (``observe.budget``), rewritten after every
  model call;
- ``.t2pbi/events.jsonl``: the live record of steps, calls, tool calls and LLM failures
  (``observe.recorder``);
- ``.t2pbi/process.json``: whether its process is alive (``t2pbi.control``);
- ``.refine/``: each round's page captures and judgements;
- ``.t2pbi/run.json`` (the CLI's settings) or, for ``scripts/run_example.py``, its
  ``example.json`` one folder up;
- beside the project, what a finished run hands over: ``handover.md`` (shown as a page,
  :func:`render_markdown`), ``problems.csv``, the ``data`` folder of a packaged run, and git.

No FastAPI here: :class:`RunReader` turns a folder into plain views (pydantic), cached by the
files' times, so reading a run that is going costs a deserialized state only after a step ends.
"""

from __future__ import annotations

import base64
import json
import subprocess
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from t2pbi import control
from t2pbi.graph.checkpoint import CHECKPOINTS
from t2pbi.graph.pipeline import RunStatus, SavedRun, check_more_rounds, saved_run
from t2pbi.graph.state import MigrationContext, MigrationState
from t2pbi.refine import pictures
from t2pbi.refine.ledger import ledger
from t2pbi.refine.problems import rank, retryable
from t2pbi.ui import words

RUN_SETTINGS = "run.json"
SPENDING = "spend.json"
EVENTS = "events.jsonl"
CONSOLE = "console.log"
HANDOVER = "handover.md"
LEDGER = "problems.csv"
EXAMPLE_SETTINGS = "example.json"
# How deep under the runs root a run's folder may be: out/<workbook>/<stamp>/project.
MAX_DEPTH = 4

Status = Literal["running", "paused", "interrupted", "finished", "failed", "unknown"]


# ---------------------------------------------------------------------------- the views


class ProblemCounts(BaseModel):
    open: int = 0
    resolved: int = 0
    set_aside: int = 0


class RunSummary(BaseModel):
    """A run, as the list of runs shows it."""

    id: str  # its folder, relative to the runs root, with forward slashes
    key: str  # the same, as one URL segment (run_key)
    folder: str
    name: str  # the workbook's name
    started: str | None = None
    status: Status
    status_text: str
    detail: str = ""  # a line on the status: what it is doing, why it paused, why it couldn't start
    round: int = 0
    rounds: int = 0
    refine: bool = False
    spent: float | None = None
    budget: float | None = None
    currency: str = "USD"
    problems: ProblemCounts = Field(default_factory=ProblemCounts)
    can_resume: bool = False  # a CLI run (it has its settings); run_example runs resume from the script
    can_extend: bool = False  # a CLI run that finished and can be given more rounds (pipeline.check_more_rounds)
    resume_hint: str = ""
    pause_requested: bool = False
    updated: str | None = None  # the last thing it wrote


class Stage(BaseModel):
    key: str
    label: str
    state: Literal["done", "now", "paused", "todo"]
    seconds: float = 0.0


class Now(BaseModel):
    step: str  # the graph node
    text: str  # it, in plain words
    since: str | None = None  # when it started
    calls: int = 0  # the agent's model calls this round
    max_calls: int = 0  # its budget of calls per round


class CostRow(BaseModel):
    step: str
    label: str
    cost: float
    calls: int
    tokens: int


class Spending(BaseModel):
    spent: float = 0.0
    budget: float | None = None
    currency: str = "USD"
    calls: int = 0
    tokens: int = 0
    cached: int = 0
    added: list[dict] = Field(default_factory=list)
    rows: list[CostRow] = Field(default_factory=list)


class StageTime(BaseModel):
    label: str
    seconds: float


class PauseView(BaseModel):
    reason: str
    reason_text: str
    detail: str
    next: str  # where it goes on, in plain words
    finish: str  # where it ends if told to finish
    can_finish: bool = True
    summary: str | None = None


class Signal(BaseModel):
    """Something that says the agents are struggling, computed so nobody has to eyeball it."""

    # Only open problems get one, one signal per kind, and a click lists them (the owner, 2026-12-15
    # and 16): a problem set aside or resolved is in the problem list's own filters.
    kind: Literal["tried", "came_back", "no_progress", "call_budget", "llm"]
    title: str
    detail: str = ""
    keys: list[str] = Field(default_factory=list)  # the problems it is about; none for the run's own
    label: str = ""  # the problem list's filter chip that lists them


class Activity(BaseModel):
    at: str
    kind: str
    text: str
    detail: str = ""  # the technical line, one click away
    level: Literal["info", "warn", "error"] = "info"


class RoundView(BaseModel):
    round: int
    summary: str = ""
    targets: list[str] = Field(default_factory=list)
    resolved: list[str] = Field(default_factory=list)
    new: list[str] = Field(default_factory=list)
    open: int = 0
    opened: bool = True
    commit: str | None = None
    changed: list[str] = Field(default_factory=list)
    said: list[dict] = Field(default_factory=list)  # {key, verdict, said}


class PageRound(BaseModel):
    round: int
    capture: bool = False  # a Power BI capture is kept for this round
    score: int | None = None
    summary: str = ""
    findings: list[dict] = Field(default_factory=list)  # {key, check, severity, note}


class PageView(BaseModel):
    name: str
    page_id: str | None = None
    references: int = 0  # Tableau screenshots
    rounds: list[PageRound] = Field(default_factory=list)


class Deliverable(BaseModel):
    """Something a finished run made, for whoever takes the work on: where it is and what it is for."""

    kind: Literal["project", "handover", "problems", "data", "history"]
    title: str
    what: str
    path: str


class MoreRounds(BaseModel):
    """What more rounds would work on, and what a round has cost so far: the "More rounds" box."""

    open: int  # open problems the agent can work on: first
    set_aside: int  # set-aside ones it could still work on: once no open one is left
    plan: str = ""  # the two, in a sentence
    # The problems the user can pick for them instead (the owner's decision, 2026-12-15): the open
    # ones in the order the rounds would take them, then the ones set aside.
    candidates: list[str] = Field(default_factory=list)
    picked_plan: str = ""  # what picked rounds work on, in a sentence
    per_round: float | None = None  # what a round has cost so far: agent, layout agent and judge
    cost: str = ""  # that, in a sentence
    budgeted: bool = False  # the run has a budget, so more rounds need more of it
    currency: str = "USD"


class Result(BaseModel):
    """A finished run's hand-off: what it made, where, and where to start."""

    headline: str
    counts: str = ""  # the problems, in a line
    start_here: str = ""
    deliverables: list[Deliverable] = Field(default_factory=list)
    more: MoreRounds | None = None  # set when it can be given more rounds


class HandoverView(BaseModel):
    """The handover brief, rendered as a page (raw HTML in it comes out as text)."""

    path: str
    written: str
    html: str


class Severity(BaseModel):
    """One step of the severity scale, in words for a reader new to it (``words.SEVERITIES``)."""

    name: str  # "S1"
    label: str  # "missing or empty"
    meaning: str


def severities() -> list[Severity]:
    return [Severity(name=name, label=label, meaning=meaning) for name, (label, meaning) in words.SEVERITIES.items()]


class RunView(BaseModel):
    """A run in full, as its own screen shows it."""

    summary: RunSummary
    stages: list[Stage] = Field(default_factory=list)
    now: Now | None = None
    spending: Spending | None = None
    times: list[StageTime] = Field(default_factory=list)
    pause: PauseView | None = None
    problems: list[dict] = Field(default_factory=list)  # refine.ledger rows
    rounds: list[RoundView] = Field(default_factory=list)
    pages: list[PageView] = Field(default_factory=list)
    signals: list[Signal] = Field(default_factory=list)
    activity: list[Activity] = Field(default_factory=list)
    pbip: str | None = None
    result: Result | None = None  # a finished run's hand-off
    console: str = ""  # the end of the process's console output, for a run that couldn't start
    severities: list[Severity] = Field(default_factory=severities)  # the legend for S0–S4
    severity_note: str = words.SEVERITY_NOTE


# ---------------------------------------------------------------------------- finding runs


def find_runs(root: Path) -> list[Path]:
    """Every run folder under ``root``: a folder holding ``.t2pbi/``, at most MAX_DEPTH down."""

    found: list[Path] = []

    def walk(folder: Path, depth: int) -> None:
        if (folder / control.RUN_DIR).is_dir():
            found.append(folder)
            return
        if depth >= MAX_DEPTH:
            return
        try:
            children = sorted(p for p in folder.iterdir() if p.is_dir() and not p.name.startswith("."))
        except OSError:
            return
        for child in children:
            walk(child, depth + 1)

    if root.is_dir():
        walk(root, 0)
    return found


def run_id(root: Path, folder: Path) -> str:
    return folder.resolve().relative_to(root.resolve()).as_posix()


def run_key(rid: str) -> str:
    """A run's id as one URL segment."""

    return base64.urlsafe_b64encode(rid.encode("utf-8")).decode("ascii").rstrip("=")


def run_folder(root: Path, key: str) -> Path:
    """The folder of the run whose key is ``key``, which must be a run under ``root`` (never a
    path outside it). KeyError otherwise."""

    try:
        rid = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise KeyError(key) from None
    folder = (root / rid).resolve()
    if not folder.is_relative_to(root.resolve()) or not (folder / control.RUN_DIR).is_dir():
        raise KeyError(key)
    return folder


# ---------------------------------------------------------------------------- reading files


def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_events(folder: Path) -> list[dict]:
    events = []
    try:
        with (folder / control.RUN_DIR / EVENTS).open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    events.append(json.loads(line))
                except ValueError:
                    continue  # a line being written as we read
    except OSError:
        pass
    return events


def _first_event_at(folder: Path) -> str | None:
    """When the event log's first record was written: the run's first session starting."""

    try:
        with (folder / control.RUN_DIR / EVENTS).open(encoding="utf-8") as stream:
            return json.loads(stream.readline()).get("at")
    except (OSError, ValueError, AttributeError):
        return None


def _tail(path: Path, lines: int = 30) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


def _mtime(path: Path) -> tuple[float, int]:
    try:
        stat = path.stat()
        return stat.st_mtime, stat.st_size
    except OSError:
        return 0.0, 0


def signature(folder: Path) -> tuple:
    """What changes when the run writes anything the UI shows."""

    run = folder / control.RUN_DIR
    return tuple(_mtime(run / name) for name in (
        CHECKPOINTS, CHECKPOINTS + "-wal", SPENDING, EVENTS, control.PROCESS, control.PAUSE_REQUEST, RUN_SETTINGS,
    ))


# ---------------------------------------------------------------------------- the reader


@dataclass
class _Cached:
    key: tuple
    saved: SavedRun
    state: MigrationState | None


class RunReader:
    """Reads run folders under ``root`` into views; the saved state is deserialized again only
    when the checkpoints changed (a step ended)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.Lock()
        self._saved: dict[Path, _Cached] = {}

    # ------------------------------------------------------------------ the saved state

    def saved(self, folder: Path) -> tuple[SavedRun, MigrationState | None]:
        run = folder / control.RUN_DIR
        key = (_mtime(run / CHECKPOINTS), _mtime(run / (CHECKPOINTS + "-wal")))
        with self._lock:
            cached = self._saved.get(folder)
        if cached is not None and cached.key == key:
            return cached.saved, cached.state
        try:
            saved = saved_run(folder)
        except Exception:  # noqa: BLE001 - a checkpoint being written, or from an older version: show what we can
            saved = SavedRun(RunStatus.NONE)
        state = None
        if saved.values:
            try:
                state = MigrationState.model_validate(saved.values)
            except Exception:  # noqa: BLE001 - a state saved by another version of t2pbi
                state = None
        with self._lock:
            self._saved[folder] = _Cached(key, saved, state)
        return saved, state

    # ------------------------------------------------------------------ settings

    def settings(self, folder: Path) -> dict:
        """The run's settings: the CLI's ``run.json``, or run_example's ``example.json``."""

        cli = _json(folder / control.RUN_DIR / RUN_SETTINGS)
        if isinstance(cli, dict):
            return {**cli, "kind": "cli"}
        example = _json(folder.parent / EXAMPLE_SETTINGS)
        if isinstance(example, dict):
            return {"input": example.get("workbook"), "reference_images": example.get("screenshots"),
                    "budget": example.get("budget"), "refine": True, "started": example.get("started"),
                    "kind": "example", "example": example.get("example")}
        return {"kind": "unknown"}

    # ------------------------------------------------------------------ the list

    def summaries(self) -> list[RunSummary]:
        runs = [self.summary(folder) for folder in find_runs(self.root)]
        return sorted(runs, key=lambda r: r.started or "", reverse=True)

    def summary(self, folder: Path, events: list[dict] | None = None) -> RunSummary:
        settings = self.settings(folder)
        saved, state = self.saved(folder)
        info = control.process_info(folder)
        spend = _json(folder / control.RUN_DIR / SPENDING) or {}
        running = control.is_running(info)
        status, _, detail = self._status(folder, saved, state, info, running, events)
        name = Path(settings.get("input") or (state.input_path if state else "") or folder.name).stem
        if settings.get("kind") == "example":
            name = settings.get("example") or name
        counts = ProblemCounts()
        if state is not None:
            for problem in state.problems:
                if problem.status == "resolved":
                    counts.resolved += 1
                elif problem.status == "parked":
                    counts.set_aside += 1
                else:
                    counts.open += 1
        # When it first started: process.json says when its latest session did (a resume rewrites it).
        started = settings.get("started") or _first_event_at(folder)
        started = started or ((info or {}).get("started") if settings.get("kind") == "cli" else None)
        started = started or _when(folder / control.RUN_DIR)
        updated = max((datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds")
                       for t, _ in signature(folder) if t), default=None)
        refine = bool(settings.get("refine")) or bool(state and state.refine_baseline)
        rid = run_id(self.root, folder)
        return RunSummary(
            id=rid, key=run_key(rid), folder=str(folder), name=name, started=started,
            status=status, status_text=words.STATUS[status], detail=detail,
            round=state.round if state else 0,
            rounds=int(settings.get("rounds") or MigrationContext.max_rounds) if refine else 0,
            refine=refine,
            spent=spend.get("spent"), budget=spend.get("budget", settings.get("budget")),
            currency=spend.get("currency") or "USD", problems=counts,
            can_resume=settings.get("kind") == "cli" and status in ("paused", "interrupted"),
            can_extend=(settings.get("kind") == "cli" and status == "finished" and state is not None
                        and check_more_rounds(state) is None),
            resume_hint=("" if settings.get("kind") == "cli" else
                         f'Started by scripts/run_example.py: resume it with --resume "{folder.parent}"'),
            pause_requested=control.pause_requested(folder),
            updated=updated,
        )

    def _status(self, folder: Path, saved: SavedRun, state: MigrationState | None, info: dict | None,
                running: bool, events: list[dict] | None) -> tuple[Status, str, str]:
        if running:
            events = read_events(folder) if events is None else events
            current = _current_step(events)
            doing = words.step(current["step"]) if current else "Starting"
            if control.pause_requested(folder):
                doing += " · pausing at the next stop point"
            return "running", words.STATUS["running"], doing
        if saved.status is RunStatus.PAUSED:
            asked = saved.interrupts[0] if saved.interrupts else {}
            return "paused", words.STATUS["paused"], words.PAUSE_REASONS.get(asked.get("reason", ""), "Paused")
        if saved.status is RunStatus.INTERRUPTED:
            step = saved.next[0] if saved.next else ""
            return "interrupted", words.STATUS["interrupted"], (
                f"Stopped during: {words.step(step).lower()}. Resume to redo that step." if step else "Resume to recover it.")
        if saved.status is RunStatus.FINISHED:
            if state is not None and state.llm_stopped:
                return "finished", words.STATUS["finished"], "Ended without the LLM"
            ready = handover_path(folder, state) is not None
            return "finished", words.STATUS["finished"], "Done: the project and its handover are ready" if ready else "Done"
        if info and info.get("exit_code") not in (None, 0):
            last = [line for line in _tail(folder / control.RUN_DIR / CONSOLE, 10).splitlines() if line.strip()]
            return "failed", words.STATUS["failed"], last[-1] if last else f"Exit code {info.get('exit_code')}"
        return "unknown", words.STATUS["unknown"], ""

    # ------------------------------------------------------------------ one run

    def view(self, folder: Path) -> RunView:
        events = read_events(folder)
        summary = self.summary(folder, events)
        saved, state = self.saved(folder)
        spend = _json(folder / control.RUN_DIR / SPENDING)
        view = RunView(summary=summary, pbip=state.pbip_path if state else None)
        view.stages = _stages(summary, saved, state, events)
        view.now = _now(summary, events) if summary.status == "running" else None
        view.spending = _spending(spend) if isinstance(spend, dict) else None
        view.times = _times(view.stages)
        if summary.status == "paused" and saved.interrupts:
            asked = saved.interrupts[0]
            reason_text = words.PAUSE_REASONS.get(asked.get("reason", ""), "Paused")
            detail = asked.get("detail", "")
            if detail.rstrip(".").casefold() == reason_text.casefold():
                detail = ""  # it only says the title again
            view.pause = PauseView(
                reason=asked.get("reason", ""), reason_text=reason_text,
                detail=detail, next=words.next_step(asked.get("resume_to")),
                finish=words.next_step(asked.get("finish_to")), summary=asked.get("summary"),
            )
        if state is not None:
            view.problems = ledger(state.problems, state.rounds)
            view.rounds = [_round(r) for r in state.rounds if r.round > 0]
            view.signals = _signals(view.problems, state, events)
        view.pages = _pages(folder, state)
        view.activity = _activity(events)
        if summary.status == "failed":
            view.console = _tail(folder / control.RUN_DIR / CONSOLE, 40)
        if summary.status == "finished":
            view.result = _result(folder, summary, state)
            if summary.can_extend and state is not None:
                view.result.more = _more_rounds(state, view.spending)
        return view

    def handover(self, folder: Path) -> HandoverView | None:
        """The run's handover brief as a page, once the run has written it."""

        _, state = self.saved(folder)
        path = handover_path(folder, state)
        if path is None:
            return None
        written = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(timespec="seconds")
        return HandoverView(path=str(path), written=written,
                            html=render_markdown(path.read_text(encoding="utf-8", errors="replace")))

    # ------------------------------------------------------------------ files the UI serves

    def capture(self, folder: Path, page_id: str, round_no: int) -> Path | None:
        return capture_path(folder, page_id, round_no)

    def reference(self, folder: Path, page: str, index: int) -> Path | None:
        """The ``index``-th Tableau screenshot of ``page``, as the run read them."""

        _, state = self.saved(folder)
        paths = (state.references.get(page) if state else None) or []
        return Path(paths[index]) if 0 <= index < len(paths) and Path(paths[index]).is_file() else None

    def diff(self, folder: Path, round_no: int, full: bool = False) -> str:
        """The files a round's commit changed (``git show --stat``), or its whole diff."""

        _, state = self.saved(folder)
        commit = next((r.commit for r in (state.rounds if state else []) if r.round == round_no), None)
        if not commit:
            return ""
        args = ["git", "-C", str(folder), "show", "--no-color", commit] + ([] if full else ["--stat"])
        try:
            done = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return done.stdout[:400_000]


# ---------------------------------------------------------------------------- building the views


def _when(path: Path) -> str | None:
    t, _ = _mtime(path)
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds") if t else None


def _current_step(events: list[dict]) -> dict | None:
    """The step running now: the latest step started in the latest session and not ended."""

    if not events:
        return None
    session = events[-1].get("session")
    open_steps: list[dict] = []
    for event in events:
        if event.get("session") != session or event.get("kind") != "step":
            continue
        if event.get("state") == "start":
            open_steps.append(event)
        else:
            for i in range(len(open_steps) - 1, -1, -1):
                if open_steps[i]["step"] == event.get("step"):
                    del open_steps[i]
                    break
    return open_steps[-1] if open_steps else None


def _phase_stage(phase: str, step: str) -> str:
    if phase == "first pass":
        return next((key for key, _, steps in words.FIRST_PASS if step in steps), "write")
    if phase == "first assessment":
        return "assess"
    if phase.startswith("round "):
        return f"round-{phase.removeprefix('round ')}"
    return "handover"


def _stages(summary: RunSummary, saved: SavedRun, state: MigrationState | None, events: list[dict]) -> list[Stage]:
    seconds: dict[str, float] = {}
    seen: set[str] = set()
    for event in events:
        if event.get("kind") == "step" and event.get("state") != "start":
            key = _phase_stage(event.get("phase", ""), event.get("step", ""))
            seconds[key] = seconds.get(key, 0.0) + float(event.get("seconds") or 0.0)
            seen.add(key)
    stages = [Stage(key=key, label=label, state="todo", seconds=seconds.get(key, 0.0))
              for key, label, _ in words.FIRST_PASS]
    if summary.refine:
        stages.append(Stage(key="assess", label="Layout and first look", state="todo", seconds=seconds.get("assess", 0.0)))
        last = max(summary.rounds, summary.round)
        stages += [Stage(key=f"round-{k}", label=f"Round {k}", state="todo", seconds=seconds.get(f"round-{k}", 0.0))
                   for k in range(1, last + 1)]
        stages.append(Stage(key="handover", label="Handover", state="todo", seconds=seconds.get("handover", 0.0)))

    # What is done: the state says it, whatever the events (an older run has none).
    done: set[str] = set(seen)
    if state is not None:
        if state.pbip_path is not None:
            done |= {key for key, _, _ in words.FIRST_PASS}
        done |= {"assess" if r.round == 0 else f"round-{r.round}" for r in state.rounds}
    if saved.status is RunStatus.FINISHED:
        done |= {s.key for s in stages if s.seconds or s.key in seen}
        done.add("handover")
    now_key = None
    if summary.status == "running":
        current = _current_step(events)
        if current is not None:
            now_key = _phase_stage(current.get("phase", ""), current.get("step", ""))
    for stage in stages:
        if stage.key == now_key:
            stage.state = "now"
        elif stage.key in done:
            stage.state = "done"
    if summary.status in ("paused", "interrupted"):  # the stage it waits at
        waiting = next((s for s in stages if s.state == "todo"), None)
        if waiting is not None:
            waiting.state = "paused"
    if saved.status is RunStatus.FINISHED:  # rounds it didn't need (no problems left, or told to finish)
        stages = [s for s in stages if not (s.key.startswith("round-") and s.state == "todo")]
    return stages


def _now(summary: RunSummary, events: list[dict]) -> Now | None:
    current = _current_step(events)
    if current is None:
        return Now(step="", text="Starting")
    text = words.step(current["step"])
    phase = current.get("phase", "")
    if phase.startswith("round "):
        text = f"Round {phase.removeprefix('round ')} · {text.lower()}"
    calls = 0
    if current["step"] == "fix_round":
        calls = sum(1 for e in events if e.get("kind") == "call" and e.get("step") == "fix_round"
                    and e.get("phase") == phase and e.get("session") == current.get("session"))
    return Now(step=current["step"], text=text, since=current.get("at"), calls=calls,
               max_calls=MigrationContext.max_round_steps if current["step"] == "fix_round" else 0)


def _spending(spend: dict) -> Spending:
    usage = spend.get("usage") or {}
    rows = []
    for name, step in (spend.get("steps") or {}).items():
        step_usage = step.get("usage") or {}
        rows.append(CostRow(step=name, label=words.spender(name), cost=float(step.get("cost") or 0.0),
                            calls=int(step.get("calls") or 0),
                            tokens=int(step_usage.get("input", 0)) + int(step_usage.get("output", 0))))
    rows.sort(key=lambda r: -r.cost)
    return Spending(spent=float(spend.get("spent") or 0.0), budget=spend.get("budget"),
                    currency=spend.get("currency") or "USD", calls=int(spend.get("calls") or 0),
                    tokens=int(usage.get("input", 0)) + int(usage.get("output", 0)),
                    cached=int(usage.get("cached", 0)), added=list(spend.get("added") or []), rows=rows)


def _times(stages: list[Stage]) -> list[StageTime]:
    return [StageTime(label=s.label, seconds=round(s.seconds, 1)) for s in stages if s.seconds]


def _round(outcome: Any) -> RoundView:
    return RoundView(
        round=outcome.round, summary=outcome.summary, targets=list(outcome.targets), resolved=list(outcome.resolved),
        new=list(outcome.new), open=len(outcome.open), opened=outcome.opened, commit=outcome.commit,
        changed=list(outcome.changed),
        said=[{"key": key, "verdict": verdict, "said": said} for key, (verdict, said) in outcome.said.items()],
    )


def _signals(problems: list[dict], state: MigrationState, events: list[dict]) -> list[Signal]:
    signals: list[Signal] = []
    still_open = [row for row in problems if row.get("status") == "open"]
    groups = (
        ("tried", "tried twice or more", "Tried twice or more, still open",
         [r for r in still_open if int(r.get("attempts") or 0) >= 2]),
        ("came_back", "came back after being resolved", "Came back, still open",
         [r for r in still_open if r.get("came_back_in_rounds")]),
    )
    for kind, what, label, rows in groups:
        if rows:
            many = len(rows) > 1
            signals.append(Signal(
                kind=kind, keys=[row["key"] for row in rows], label=label,
                title=f"{len(rows)} open problem{'s' if many else ''} {what}",
                detail="; ".join(" · ".join(x for x in (r.get("page"), r.get("element")) if x) or r["key"] for r in rows),
            ))
    for outcome in state.rounds:
        if outcome.round > 0 and outcome.targets and not outcome.resolved:
            signals.append(Signal(kind="no_progress", title=f"Round {outcome.round} resolved nothing",
                                  detail=f"It targeted {len(outcome.targets)} problem(s)."))
    per_round: dict[tuple, int] = {}
    for event in events:
        if event.get("kind") == "call" and event.get("step") == "fix_round":
            key = (event.get("session"), event.get("phase"))
            per_round[key] = per_round.get(key, 0) + 1
    for (_, phase), calls in sorted(per_round.items(), key=lambda kv: str(kv[0])):
        if calls >= MigrationContext.max_round_steps:
            signals.append(Signal(kind="call_budget", title=f"{str(phase).capitalize()} used its whole call budget",
                                  detail=f"{calls} model calls: the agent stopped before it said it was done."))
    failures: dict[str, int] = {}
    for event in events:
        if event.get("kind") == "failure":
            failures[event.get("failure", "failure")] = failures.get(event.get("failure", "failure"), 0) + 1
    if failures:
        signals.append(Signal(kind="llm", title="LLM trouble",
                              detail=", ".join(f"{n} {kind}{'s' if n > 1 else ''}" for kind, n in failures.items())))
    return signals


def capture_path(folder: Path, page_id: str, round_no: int) -> Path | None:
    """A page's Power BI capture after round ``round_no``: the copy kept for that round, else the
    latest one when that round is the page's latest judged (runs before 2026-12-15)."""

    work = pictures.work_dir(folder)
    kept = pictures.round_shot_path(work, round_no, page_id)
    if kept.is_file():
        return kept
    judged = sorted(_judged_rounds(work, page_id))
    if judged and judged[-1] == round_no and pictures.shot_path(work, page_id).is_file():
        return pictures.shot_path(work, page_id)
    return None


def _judged_rounds(work: Path, page_id: str) -> list[int]:
    rounds = []
    for record in (work / "judge").glob(f"round-*/{page_id}.json"):
        try:
            rounds.append(int(record.parent.name.removeprefix("round-")))
        except ValueError:
            continue
    return rounds


def _pages(folder: Path, state: MigrationState | None) -> list[PageView]:
    """The pages with Tableau screenshots, and every page the judge looked at, with what it found
    after each round."""

    work = pictures.work_dir(folder)
    pages: dict[str, PageView] = {}
    for name, paths in (state.references.items() if state else []):
        pages[name] = PageView(name=name, references=len(paths))
    for record in sorted((work / "judge").glob("round-*/*.json")):
        data = _json(record)
        if not isinstance(data, dict) or not data.get("page"):
            continue
        try:
            round_no = int(record.parent.name.removeprefix("round-"))
        except ValueError:
            continue
        page = pages.setdefault(data["page"], PageView(name=data["page"]))
        page.page_id = record.stem
        findings = [{"key": key, "check": key.split("::", 1)[-1], "severity": f.get("severity"), "note": f.get("note", "")}
                    for key, f in (data.get("findings") or {}).items() if isinstance(f, dict)]
        page.rounds.append(PageRound(round=round_no, score=data.get("score"), summary=data.get("summary") or "",
                                     findings=sorted(findings, key=lambda f: f["severity"] or 9)))
    if state is not None:
        for name, shot in state.shots.items():
            if name in pages and pages[name].page_id is None:
                pages[name].page_id = shot.page_id
    for page in pages.values():
        page.rounds.sort(key=lambda r: r.round)
        for entry in page.rounds:
            entry.capture = page.page_id is not None and capture_path(folder, page.page_id, entry.round) is not None
    return sorted(pages.values(), key=lambda p: p.name)


def _activity(events: list[dict], limit: int = 300) -> list[Activity]:
    feed: list[Activity] = []
    for event in events[-limit:]:
        kind, step = event.get("kind"), event.get("step", "")
        at = event.get("at", "")
        if kind == "session":
            text = f"Session {event.get('session')} {'started' if event.get('state') == 'start' else 'ended'}"
            feed.append(Activity(at=at, kind=kind, text=text))
        elif kind == "step":
            state = event.get("state")
            if state == "start":
                feed.append(Activity(at=at, kind=kind, text=words.step(step), detail=f"{step} · {event.get('phase')}"))
            elif state == "error":
                feed.append(Activity(at=at, kind=kind, text=f"Failed: {words.step(step).lower()}", level="error",
                                     detail=f"{step}: {event.get('error', '')}"))
            elif state == "paused":
                feed.append(Activity(at=at, kind=kind, text="Paused", level="warn", detail=step))
        elif kind == "call":
            usage = event.get("usage") or {}
            tokens = int(usage.get("input", 0)) + int(usage.get("output", 0))
            if event.get("error"):
                feed.append(Activity(at=at, kind=kind, text=f"A model call failed in {words.step(step).lower()}",
                                     level="error", detail=event["error"]))
            else:
                feed.append(Activity(at=at, kind=kind, text=f"Model answered ({event.get('seconds', 0):.0f} s, "
                                     f"{tokens:,} tokens)", detail=f"{step} · {event.get('phase')}"))
        elif kind == "tool":
            feed.append(Activity(at=at, kind=kind, text=f"Agent used {event.get('tool')}",
                                 level="warn" if event.get("error") else "info",
                                 detail=(event.get("error") or event.get("args") or "")))
        elif kind == "failure":
            feed.append(Activity(at=at, kind=kind, text=f"LLM trouble: {event.get('failure')}", level="warn",
                                 detail=f"{step}: {event.get('what', '')}"))
    feed.reverse()
    return feed


# ---------------------------------------------------------------------------- the hand-off


def project_folder(folder: Path, state: MigrationState | None) -> Path:
    """Where the project and what is handed over with it are: beside the ``.pbip`` (the run's
    folder for a CLI run, ``.../project`` for run_example's)."""

    return Path(state.pbip_path).parent if state is not None and state.pbip_path else folder


def handover_path(folder: Path, state: MigrationState | None) -> Path | None:
    path = project_folder(folder, state) / HANDOVER
    return path if path.is_file() else None


def render_markdown(text: str) -> str:
    """Markdown as HTML, for the handover page. Raw HTML is off: the brief holds what the LLM wrote
    and names from a third-party workbook, so any markup in them must come out as text (and
    markdown-it refuses ``javascript:`` links)."""

    from markdown_it import MarkdownIt

    return MarkdownIt("commonmark", options_update={"html": False}).enable(["table", "strikethrough"]).render(text)


def _result(folder: Path, summary: RunSummary, state: MigrationState | None) -> Result:
    """A finished run's hand-off: what it made, each with its full path, and where to start."""

    if state is None or not state.pbip_path or not Path(state.pbip_path).is_file():
        return Result(headline=words.RESULT["no_project"])
    pbip = Path(state.pbip_path)
    project = pbip.parent

    def deliverable(kind: str, path: Path) -> Deliverable:
        title, what = words.DELIVERABLES[kind]
        return Deliverable(kind=kind, title=title, what=what, path=str(path))

    made = [deliverable("project", pbip)]
    if (project / HANDOVER).is_file():
        made.append(deliverable("handover", project / HANDOVER))
    if (project / LEDGER).is_file():
        made.append(deliverable("problems", project / LEDGER))
    if (project / "data").is_dir():
        made.append(deliverable("data", project / "data"))
    if (project / ".git").exists() and summary.refine:
        made.append(deliverable("history", project))

    counts = summary.problems
    found = counts.open + counts.resolved + counts.set_aside
    still = counts.open + counts.set_aside
    if not summary.refine:
        line = "Refinement didn't run: this is the first pass as the rules and the translator wrote it."
    elif not found:
        line = "The refinement found no problem."
    else:
        line = (f"{counts.resolved} of {found} problem{'s' if found != 1 else ''} resolved; {still} still open"
                + (f", {counts.set_aside} of them set aside" if counts.set_aside else "") + ".")
    if (project / HANDOVER).is_file():
        start = ("Read the handover, starting with “Still open”, then open the project in Power BI Desktop."
                 if still else "Read the handover, then open the project in Power BI Desktop.")
    else:
        start = "Open the project in Power BI Desktop."
    headline = words.RESULT["no_llm" if state.llm_stopped else "ready"]
    return Result(headline=headline, counts=line, start_here=start, deliverables=made)


# The steps a refinement round pays for: the agent, the layout agent, the judge.
ROUND_SPENDERS = ("fix_round", "fix_layout", "judge_pages")


def _more_rounds(state: MigrationState, spending: Spending | None) -> MoreRounds:
    """What more rounds would work on, and what a round has cost so far (the first look's layout
    and judgement included, so it errs high)."""

    rounds = max(len(state.rounds) - 1, 0)
    per_round = None
    if spending is not None and rounds:
        cost = sum(row.cost for row in spending.rows if row.step in ROUND_SPENDERS)
        per_round = round(cost / rounds, 2) if cost else None
    first, then = rank(state.problems), retryable(state.problems)
    currency = spending.currency if spending is not None else "USD"
    return MoreRounds(open=len(first), set_aside=len(then), plan=words.more_rounds_plan(len(first), len(then)),
                      candidates=[p.key for p in [*first, *then]], picked_plan=words.MORE_ROUNDS_PICKED,
                      per_round=per_round,
                      cost=f"A round has cost about {per_round:.2f} {currency} so far." if per_round else "",
                      budgeted=spending is not None and spending.budget is not None, currency=currency)
