"""Tests for the migration graph: its shape, its routing, and its loops."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from t2pbi.graph import (
    MigrationContext,
    MigrationState,
    build_graph,
    migrate,
    nodes,
    run_config,
)
from t2pbi.ingest import load_workbook
from t2pbi.ir.tableau_ir import TableauCalculatedField
from t2pbi.llm import NoAnswerChat
from t2pbi.mapping.model_mapper import UNTRANSLATED_DAX
from t2pbi.mapping.report import IssueSeverity
from t2pbi.parse import parse_workbook
from t2pbi.refine.problems import Problem, ProblemSource, RoundOutcome
from t2pbi.refine.workspace import Workspace

_BROKEN = "SUM('Superstore'[Sales]"
_VALID = "SUM('Superstore'[Sales])"


def _run(twb, out_dir, context: MigrationContext) -> tuple[list[str], MigrationState]:
    """Run the graph once; return the node names in execution order and the final state."""

    visited: list[str] = []
    final: dict = {}
    for mode, chunk in build_graph().stream(
        MigrationState(input_path=str(twb), out_dir=str(out_dir)),
        run_config(context),  # as migrate() runs it: the LLM breaker among the callbacks
        context=context,
        stream_mode=["updates", "values"],
    ):
        if mode == "updates":
            visited.extend(chunk)
        else:
            final = chunk
    return visited, MigrationState.model_validate(final)


def test_graph_shape():
    graph = build_graph().get_graph()
    assert set(graph.nodes) == {
        "__start__",
        "ingest",
        "unpack_extracts",
        "map_model",
        "translate_expressions",
        "validate_expressions",
        "map_visuals",
        "stop_without_llm",
        "assemble",
        "validate_tmdl",
        "validate_pbir",
        "open_desktop",
        "close_desktop",
        "prepare_workspace",
        "fix_layout",
        "assess",
        "judge_pages",
        "reconcile",
        "plan_round",
        "fix_round",
        "sync_desktop",
        "finalize_refine",
        "write_handover",
        "pause",
        "recover",
        "extend_refine",
        "__end__",
    }
    edges = {(e.source, e.target, e.data, e.conditional) for e in graph.edges}
    assert ("ingest", "unpack_extracts", "packaged_data", True) in edges
    assert ("ingest", "map_model", "source_connections", True) in edges
    assert ("unpack_extracts", "map_model", None, False) in edges
    # Decisions are conditional edges with named routes, not branches hidden inside nodes.
    assert ("map_model", "translate_expressions", "translate", True) in edges
    assert ("map_model", "map_visuals", "nothing_to_translate", True) in edges
    assert ("validate_expressions", "translate_expressions", "repair", True) in edges
    assert ("validate_expressions", "map_visuals", "done", True) in edges
    assert ("map_visuals", "assemble", "done", True) in edges
    # An LLM that stops answering stops the run: in the first pass before the project is written.
    assert ("validate_expressions", "stop_without_llm", "llm_lost", True) in edges
    assert ("map_visuals", "stop_without_llm", "llm_lost", True) in edges
    assert ("stop_without_llm", "__end__", "end", True) in edges
    assert ("assemble", "validate_tmdl", "validate", True) in edges
    assert ("assemble", "__end__", "skip", True) in edges
    assert ("validate_tmdl", "validate_pbir", None, False) in edges
    # Every run proves the project opens in Desktop; skipping it is for tests and scoring only.
    assert ("validate_pbir", "open_desktop", "desktop", True) in edges
    assert ("validate_pbir", "__end__", "skip", True) in edges
    assert ("open_desktop", "prepare_workspace", "refine", True) in edges
    assert ("open_desktop", "close_desktop", "done", True) in edges
    assert ("close_desktop", "write_handover", None, False) in edges
    # The layout stage before each assessment, on the pages changed since it last looked
    # (DEVLOG 2026-12-09, a layout stage): skipped when none did.
    assert ("prepare_workspace", "fix_layout", "layout", True) in edges
    assert ("prepare_workspace", "assess", "measure", True) in edges
    assert ("fix_layout", "assess", "measure", True) in edges
    assert ("fix_layout", "sync_desktop", "reopen", True) in edges
    assert ("fix_layout", "stop_without_llm", "llm_lost", True) in edges
    # Refinement in rounds: measure, reconcile the issue list, fix the most severe, reopen Desktop,
    # measure again.
    assert ("assess", "judge_pages", None, False) in edges
    assert ("judge_pages", "reconcile", None, False) in edges
    assert ("reconcile", "plan_round", "round", True) in edges
    assert ("reconcile", "finalize_refine", "done", True) in edges
    # ... and in refinement on its latest round that opens and validates.
    assert ("reconcile", "stop_without_llm", "llm_lost", True) in edges
    assert ("stop_without_llm", "finalize_refine", "finalize", True) in edges
    assert ("plan_round", "fix_round", None, False) in edges
    assert ("fix_round", "sync_desktop", None, False) in edges
    assert ("sync_desktop", "fix_layout", "layout", True) in edges
    assert ("sync_desktop", "assess", "measure", True) in edges
    assert ("sync_desktop", "finalize_refine", "lost", True) in edges
    assert ("finalize_refine", "write_handover", None, False) in edges
    # Every run that opened Desktop ends with its handover brief and problem ledger.
    assert ("write_handover", "__end__", None, False) in edges
    # A run that can pause does, between steps: its budget spent, or the LLM lost (the owner's
    # decisions, 2026-12-14); then it goes on, or ends, where the state says.
    # (A route named as its target node is drawn without a label.)
    for source in ("validate_expressions", "map_visuals", "open_desktop", "fix_layout", "reconcile"):
        assert (source, "pause", None, True) in edges
    for target in ("translate_expressions", "map_visuals", "assemble", "open_desktop", "close_desktop", "plan_round",
                   "sync_desktop", "finalize_refine"):
        assert ("pause", target, None, True) in edges
    # A run cut off mid-step (a crash, a reboot, Ctrl+C) and resumed starts with recover, which
    # goes on with the step it was in (DEVLOG 2026-12-14); a new run starts with ingest.
    assert ("__start__", "ingest", None, True) in edges and ("__start__", "recover", None, True) in edges
    for target in ("fix_round", "assess", "sync_desktop", "open_desktop", "translate_expressions", "write_handover"):
        assert ("recover", target, None, True) in edges
    # A finished run given more rounds (the owner's request, 2026-12-15) starts with
    # extend_refine, which takes it back into its rounds; a pause first if its budget is spent.
    assert ("__start__", "extend_refine", "extend", True) in edges and ("recover", "extend_refine", None, True) in edges
    assert ("extend_refine", "plan_round", "round", True) in edges
    assert ("extend_refine", "pause", None, True) in edges
    assert ("extend_refine", "finalize_refine", "done", True) in edges


def test_every_run_translates_with_the_llm(superstore_twb, tmp_path):
    """There is no path around the LLM: a model that never answers still gets every attempt."""

    visited, _ = _run(superstore_twb, tmp_path, MigrationContext(chat_model=NoAnswerChat(), run_output_validation=False))
    assert visited == [
        "ingest",
        "map_model",
        "translate_expressions", "validate_expressions",  # first attempt
        "translate_expressions", "validate_expressions",  # repair
        "map_visuals",
        "assemble",
    ]


def test_a_run_without_a_chat_model_is_refused(superstore_twb, tmp_path):
    import pytest

    with pytest.raises(ValueError, match="t2pbi needs an LLM"):
        migrate(superstore_twb, tmp_path, MigrationContext(chat_model=None, run_output_validation=False))


def test_repair_loop_fixes_unbalanced_dax(superstore_twb, tmp_path, fake_chat):
    # First pass: the first field gets broken DAX, the second valid. The repair pass fixes the first.
    chat = fake_chat([_BROKEN, _VALID])
    visited, state = _run(
        superstore_twb, tmp_path, MigrationContext(chat_model=chat, run_output_validation=False)
    )

    assert visited[2:6] == [
        "translate_expressions",
        "validate_expressions",
        "translate_expressions",
        "validate_expressions",
    ]
    assert all(m.expression == _VALID for m in state.model.tables[0].measures if m.display_folder != "Parameters")
    assert not [i for i in state.issues if i.severity is IssueSeverity.ERROR]

    # Only the rejected field is retried, and its prompt carries the rejection reason.
    repairs = [p for p in chat.prompts if "previous attempt was invalid" in p]
    assert len(chat.prompts) == 3
    assert len(repairs) == 1
    assert "Unbalanced parenthesis" in repairs[0]


def test_attempt_budget_ends_loop_with_errors(superstore_twb, tmp_path, fake_chat):
    chat = fake_chat(_BROKEN)  # always unbalanced
    context = MigrationContext(chat_model=chat, run_output_validation=False, max_translation_attempts=3)

    visited, state = _run(superstore_twb, tmp_path, context)

    assert visited.count("translate_expressions") == 3
    assert visited.count("validate_expressions") == 3
    for measure in state.model.tables[0].measures:
        if measure.display_folder != "Parameters":
            assert measure.expression == UNTRANSLATED_DAX
    errors =[i for i in state.issues if i.severity is IssueSeverity.ERROR]
    assert len(errors) == 2
    assert all("Could not produce valid DAX" in i.message for i in errors)


def test_output_validation_runs_both_validators_when_enabled(superstore_twb, tmp_path, monkeypatch):
    pbir = {"result": "succeeded", "errorCount": 0, "warningCount": 0, "diagnostics": {}}
    tmdl = {
        "result": "failed",
        "diagnostics": [
            {"severity": "error", "kind": "format", "file": "./tables/T", "line": 4,
             "message": "TMDL Format Error:\r\n\tInvalid indentation was detected!"}
        ],
    }
    seen_paths = []
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: pbir)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda path: seen_paths.append(path) or tmdl)

    visited, state = _run(superstore_twb, tmp_path, MigrationContext(chat_model=NoAnswerChat(), use_desktop=False))

    assert visited[-2:] == ["validate_tmdl", "validate_pbir"]
    assert seen_paths == [tmp_path / "superstore.SemanticModel" / "definition"]
    assert any(i.stage == "pbir" and "succeeded" in i.message for i in state.issues)
    tmdl_errors = [i for i in state.issues if i.stage == "tmdl" and i.severity is IssueSeverity.ERROR]
    assert [(i.object_name, i.message) for i in tmdl_errors] == [
        ("./tables/T:4", "TMDL format error: TMDL Format Error: Invalid indentation was detected!")
    ]


def test_a_validator_that_doesnt_run_is_a_warning_the_project_wasnt_validated(superstore_twb, tmp_path, monkeypatch):
    """The CLI won't start without the validators; a library caller without them, or a tool that
    fails to run, still gets the project, with a warning per check that didn't happen."""

    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)

    _, state = _run(superstore_twb, tmp_path, MigrationContext(chat_model=NoAnswerChat(), use_desktop=False))

    validator_issues = [i for i in state.issues if i.stage in ("tmdl", "pbir") and i.object_name == "validator"]
    assert {(i.stage, i.severity) for i in validator_issues if "wasn't validated" in i.message} == {
        ("tmdl", IssueSeverity.WARNING), ("pbir", IssueSeverity.WARNING),
    }


def test_route_expressions():
    with_llm = SimpleNamespace(context=MigrationContext(chat_model=object()))
    empty = MigrationState(input_path="x", out_dir="y")
    pending = empty.model_copy(
        update={"pending_expressions": {"T::m": TableauCalculatedField(name="[m]", formula="1")}}
    )

    assert nodes.route_expressions(empty, with_llm) == "nothing_to_translate"
    assert nodes.route_expressions(pending, with_llm) == "translate"


def test_route_refine():
    """Refinement needs Desktop's evidence: on a project Desktop opened, or refused (making it open
    is then the first work item); never when Desktop couldn't be used."""

    opened = MigrationState(input_path="x", out_dir="y", desktop_status="open")
    asked = SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), refine=True))
    assert nodes.route_refine(opened, SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat()))) == "done"
    assert nodes.route_refine(opened, asked) == "refine"
    assert nodes.route_refine(opened.model_copy(update={"desktop_status": "refused"}), asked) == "refine"
    assert nodes.route_refine(opened.model_copy(update={"desktop_status": "unavailable"}), asked) == "done"


def test_refinement_without_desktop_or_validation_is_refused(superstore_twb, tmp_path):
    import pytest

    for off in ({"use_desktop": False}, {"run_output_validation": False}):
        with pytest.raises(ValueError, match="Refinement needs the validators and Power BI Desktop"):
            migrate(superstore_twb, tmp_path, MigrationContext(chat_model=NoAnswerChat(), refine=True, **off))


def test_refine_builds_a_workspace_and_an_issue_list(book1_twb, tmp_path, monkeypatch, fake_chat, fake_desktop):
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    context = MigrationContext(chat_model=fake_chat("BLANK()"), refine=True, max_translation_attempts=1, max_rounds=0)

    visited, state = _run(book1_twb, tmp_path, context)

    assert visited[-7:] == ["open_desktop", "prepare_workspace", "assess", "judge_pages", "reconcile", "finalize_refine", "write_handover"]
    assert (tmp_path / ".git").is_dir() and state.refine_baseline
    keys = {p.key: p for p in state.problems}
    # From the workbook alone (no oracle). The first pass now binds every field Book1's sheets
    # show (date levels included), so there are no field problems.
    assert not any(p.check.startswith("fields[") for p in state.problems)
    # Each untranslated calculation is a model problem, on the pages that show it.
    ratio = keys["(model)::untranslated: measure 'profit ratio'"]
    assert (ratio.level, ratio.severity, ratio.error) == ("model", 1, True)
    assert set(ratio.pages) == {"Executive Overview", "Tooltip: Profit Ratio by City"}
    assert state.rounds[0].round == 0 and state.rounds[0].commit == state.refine_baseline
    assert any(i.stage == "refine" and i.message.startswith("Found ") for i in state.issues)


def test_packaged_data_is_opt_in():
    state = MigrationState(input_path="x.twbx", out_dir="y")
    default = SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat()))
    assert nodes.route_packaged_data(state, default) == "source_connections"
    opted = SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), use_packaged_data=True))
    assert nodes.route_packaged_data(state, opted) == "packaged_data"


def test_route_desktop():
    state = MigrationState(input_path="x", out_dir="y")
    assert nodes.route_desktop(state, SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat()))) == "desktop"
    assert nodes.route_desktop(state, SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), use_desktop=False))) == "skip"


def test_route_rounds():
    """Another round while there is work and rounds are left: a fixed budget. Rounds aren't scored
    (the owner's decisions, 2026-12-08 and 2026-12-09), so more problems found doesn't stop it."""

    work = Problem(key="P::title", source=ProblemSource.DERIVED, level="page", severity=4, pages=["P"])
    ctx = SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), max_rounds=3))
    state = MigrationState(input_path="x", out_dir="y", desktop_status="open", problems=[work], round=1,
                           rounds=[RoundOutcome(round=0, open=["P::title"]), RoundOutcome(round=1, open=["P::title"])])

    assert MigrationContext(chat_model=None).max_rounds == 5
    assert nodes.route_rounds(state, ctx) == "round"
    assert nodes.route_rounds(state.model_copy(update={"round": 3}), ctx) == "done"  # out of rounds
    assert nodes.route_rounds(state.model_copy(update={"problems": []}), ctx) == "done"  # nothing to do
    parked = work.model_copy(update={"status": "parked"})
    assert nodes.route_rounds(state.model_copy(update={"problems": [parked]}), ctx) == "done"
    assert nodes.route_rounds(state.model_copy(update={"desktop_status": "unavailable"}), ctx) == "done"


def test_route_after_sync():
    state = MigrationState(input_path="x", out_dir="y", desktop_status="open")
    assert nodes.route_after_sync(state) == "measure"
    assert nodes.route_after_sync(state.model_copy(update={"desktop_status": "refused"})) == "measure"
    assert nodes.route_after_sync(state.model_copy(update={"desktop_status": "unavailable"})) == "lost"


def _written(twb: Path, tmp_path: Path) -> MigrationState:
    """A first pass written to ``tmp_path / "project"``, as the state the Desktop nodes see."""

    project = migrate(twb, tmp_path / "project", MigrationContext(chat_model=NoAnswerChat(), run_output_validation=False))
    return MigrationState(
        input_path=str(twb), out_dir=str(tmp_path), pbip_path=str(project.pbip_path),
        workbook=parse_workbook(load_workbook(twb)),
    )


def test_every_run_proves_the_project_opens_in_desktop(superstore_twb, tmp_path, monkeypatch, fake_desktop):
    """Validation, then Desktop: open, load the data, check every measure; then close it."""

    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    fake_desktop.broken = {"Total Sales": "Column 'Sales' cannot be found"}

    visited, state = _run(superstore_twb, tmp_path, MigrationContext(chat_model=NoAnswerChat()))

    assert visited[-4:] == ["validate_pbir", "open_desktop", "close_desktop", "write_handover"]
    assert fake_desktop.opened == [100] and fake_desktop.closed == [100]
    assert state.desktop_status == "open" and state.desktop_pid is None
    # What the engine found wrong is a model error: in the report, and in the facts refinement weighs.
    broken = [i for i in state.issues if i.stage == "desktop" and i.severity is IssueSeverity.ERROR]
    assert [(i.object_name, i.message) for i in broken] == [
        ("measure 'Total Sales'", "The model engine finds it broken: Column 'Sales' cannot be found")
    ]
    assert state.model_facts == {"(model)::validator: engine: measure 'Total Sales'": "Column 'Sales' cannot be found"}
    assert any(i.stage == "desktop" and i.message.startswith("Opened in Power BI Desktop") for i in state.issues)


def test_a_project_desktop_refuses_is_an_error_with_what_desktop_said(superstore_twb, tmp_path, monkeypatch,
                                                                       fake_desktop):
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    fake_desktop.refuses = lambda _dir: "Issues were found"
    said = nodes.DesktopRefusal(
        title="Issues were found", image="refused.png", objects=["Orders[Cycle B]", "Orders[Cycle A]"],
        text="A circular dependency was detected: Orders[Cycle B], Orders[Cycle A], Orders[Cycle B].",
    )
    monkeypatch.setattr(nodes, "describe_refusal", lambda title, image, project_dir: said)

    result = migrate(superstore_twb, tmp_path, MigrationContext(chat_model=NoAnswerChat()))

    refused = [i for i in result.report.issues if i.stage == "desktop" and i.severity is IssueSeverity.ERROR]
    assert [i.message for i in refused] == [f"Power BI Desktop refuses to open the project: {said.text}"]
    assert refused[0].detail == "It names: Orders[Cycle B], Orders[Cycle A]. Image of Desktop's dialog: refused.png"
    assert any(e.startswith("desktop (project): Power BI Desktop refuses") for e in result.errors)  # exit 1
    assert fake_desktop.opened == []


def test_a_desktop_that_cant_be_used_leaves_the_project_unverified(superstore_twb, tmp_path, monkeypatch,
                                                                    fake_desktop):
    """This machine's trouble, not the project's: an ERROR that it wasn't verified, and no
    refinement, since refinement needs Desktop's evidence."""

    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    fake_desktop.unavailable = lambda _dir: "Desktop has shown the dialog 'Sign in' for 60s"

    visited, state = _run(superstore_twb, tmp_path, MigrationContext(chat_model=NoAnswerChat(), refine=True))

    assert visited[-3:] == ["open_desktop", "close_desktop", "write_handover"]
    assert state.desktop_status == "unavailable" and state.refine_baseline is None
    messages = [(i.severity, i.message) for i in state.issues if i.object_name in ("(project)", "desktop")]
    unverified = "The project wasn't verified in Power BI Desktop: Desktop has shown the dialog 'Sign in' for 60s."
    assert (IssueSeverity.ERROR, unverified) in messages
    assert (IssueSeverity.WARNING, "Refinement skipped: it needs Power BI Desktop.") in messages


def test_prepare_workspace_compares_only_pages_with_a_user_screenshot(book1_sheets_twb, tmp_path):
    """No thumbnail fallback: only pages with a user screenshot get a picture to be judged
    against."""

    state = _written(book1_sheets_twb, tmp_path)

    def prepare(folder):
        return nodes.prepare_workspace(state, SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), reference_images=folder)))

    none_given = prepare(None)
    assert none_given["references"] == {} and none_given["refine_baseline"]
    assert any("No Tableau screenshots given" in i.message for i in none_given["issues"])

    shots = tmp_path / "screenshots"
    for name in ("Sales by category/view.png", "Sales by category/legend.png", "Sales by segment/view.png",
                 "sales_by_segment/view.png", "Sales/view.png"):
        (shots / name).parent.mkdir(parents=True, exist_ok=True)
        (shots / name).write_bytes(b"")
    (shots / "loose.png").write_bytes(b"")
    some = prepare(str(shots))
    assert {s: [Path(p).name for p in ps] for s, ps in some["references"].items()} == {
        "Sales by Category": ["legend.png", "view.png"]
    }
    warnings = [i.message for i in some["issues"] if i.severity is IssueSeverity.WARNING]
    assert any("several screenshot folders match" in w for w in warnings)  # Sales by segment: not judged
    assert any("named after no sheet, not used: Sales." in w for w in warnings)
    assert any("outside a sheet's folder, not used: loose.png" in w for w in warnings)

    for image in (shots / "Sales by category").iterdir():
        image.unlink()  # left: an ambiguous pair, a misnamed folder, a loose file
    left = prepare(str(shots))
    assert left["references"] == {}
    assert any("No page has screenshots" in i.message for i in left["issues"])


def test_prepare_workspace_judges_pages_only(book1_hidden_twb, tmp_path):
    """A sheet hidden in Tableau has no page: its screenshot is set aside, not called misnamed."""

    state = _written(book1_hidden_twb, tmp_path)
    shots = tmp_path / "screenshots"
    for sheet in ("Executive Overview", "Sales by Category"):  # a dashboard, a hidden sheet on it
        (shots / sheet).mkdir(parents=True)
        (shots / sheet / "view.png").write_bytes(b"")

    update = nodes.prepare_workspace(state, SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), reference_images=str(shots))))

    assert set(update["references"]) == {"Executive Overview"}
    messages = [i.message for i in update["issues"]]
    assert any("without a page of their own, not judged: Sales by Category" in m for m in messages)
    assert not any("named after no sheet" in m for m in messages)
    assert any("1 of 2 page(s)" in m for m in messages)


class FakeCapturer:
    """The judge's page captures, scripted per page display name."""

    def __init__(self, shots: dict) -> None:
        self.shots, self.page_wait = shots, None

    def __call__(self, pid, pbip, work, page_wait):
        self.pbip, self.page_wait = pbip, page_wait
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def capture(self, page, out):
        return self.shots[page.display_name]


def _judging(book1_sheets_twb, tmp_path, page: str):
    """A refinement state with Desktop open, a screenshot for ``page`` and an earlier judge problem on it."""

    state = _written(book1_sheets_twb, tmp_path)
    shots = tmp_path / "screenshots" / page
    shots.mkdir(parents=True)
    (shots / "view.png").write_bytes(b"")
    context = MigrationContext(chat_model=NoAnswerChat(), reference_images=str(shots.parent), max_page_wait=90)
    prepared = nodes.prepare_workspace(state, SimpleNamespace(context=context))
    earlier = Problem(key=f"{page}::judge: page colour", source=ProblemSource.JUDGE, level="page",
                      severity=2, detail="no colour split", pages=[page])
    state = state.model_copy(update={**{k: v for k, v in prepared.items() if k != "issues"},
                                     "desktop_status": "open", "desktop_pid": 1, "problems": [earlier],
                                     "load_times": {"Other::visual 'x'": "kept"}})
    return state, context


def test_a_page_the_judge_cant_look_at_again_is_not_measured(book1_sheets_twb, tmp_path, fake_desktop, monkeypatch):
    """Its picture never came out done: its judge problems aren't found again (which would count a
    fix as a failed attempt), they're marked unmeasured for reconcile to carry over."""

    from t2pbi.desktop.capture import Capture

    state, context = _judging(book1_sheets_twb, tmp_path, "Sales by Category")
    moving = Capture(tmp_path / "x.png", settled=False, shots=5, change=0.1,
                     reason="the page never stopped changing, even in a Desktop opened on it", own_desktop=True)
    capturer = FakeCapturer({"Sales by Category": moving})
    monkeypatch.setattr(nodes, "PageCapturer", capturer)

    update = nodes.assess(state, SimpleNamespace(context=context))

    judged = [key for key in update["unmeasured"] if "::judge:" in key]
    assert judged == ["Sales by Category::judge:"] and update["shots"] == {}  # nothing to judge
    assert not any(p.source is ProblemSource.JUDGE for p in update["findings"])
    assert capturer.pbip == Path(state.pbip_path) and capturer.page_wait == 90
    note = next(i.message for i in update["issues"] if i.object_name == "Sales by Category")
    assert note.startswith("Not judged: the page never stopped changing") and "Desktop opened on the page" in note


def test_slow_visuals_are_reported_and_kept_for_the_agent(book1_sheets_twb, tmp_path, fake_desktop, monkeypatch):
    """A page captured while a visual was still loading is handed to the judge, which is told;
    its slow visuals' load times go in the report and in the state, for the agent's evidence."""

    from t2pbi.desktop.capture import Capture, VisualLoad

    state, context = _judging(book1_sheets_twb, tmp_path, "Sales by Category")
    shot = Capture(tmp_path / "x.png", settled=True, shots=2, change=0.0, load_times=(
        VisualLoad("Sales by Category", "barChart", 181.0, False), VisualLoad("Totals", "card", 42.0, True)))
    monkeypatch.setattr(nodes, "PageCapturer", FakeCapturer({"Sales by Category": shot}))

    update = nodes.assess(state, SimpleNamespace(context=context))

    assert update["load_times"] == {
        "Other::visual 'x'": "kept",  # a page not captured again keeps its entries
        "Sales by Category::visual 'Sales by Category'": "still loading after 181 s, when the page was captured anyway",
        "Sales by Category::visual 'Totals'": "its query took about 42 s in Desktop's model engine",
    }
    assert update["shots"]["Sales by Category"].loading == ["Sales by Category"]
    lines = {(i.severity, i.message) for i in update["issues"] if i.object_name == "Sales by Category"}
    slow = ("Slow to load in Power BI Desktop: 'Sales by Category' (barChart) still loading after 181 s; "
            "'Totals' (card) about 42 s.")
    assert (IssueSeverity.WARNING, slow) in lines


PAGE = "Sales by Category"
COLOUR = f"{PAGE}::judge: page colour"


def _to_judge(book1_sheets_twb, tmp_path, **more):
    """A state after ``assess``: Desktop open, ``PAGE`` captured with a visual still loading, a
    derived check failing on it, and earlier judge problems on it and on a page not captured again."""

    from t2pbi.fidelity import read_project
    from t2pbi.refine.pictures import PageShot

    state, _ = _judging(book1_sheets_twb, tmp_path, PAGE)
    page_id = read_project(Path(state.pbip_path).parent).page(PAGE).name
    png = tmp_path / "shot.png"
    png.write_bytes(b"")
    derived = Problem(key=f"{PAGE}::fields[Order Date:month]", source=ProblemSource.DERIVED, level="page",
                      severity=1, detail="bound: ['Order Date']", pages=[PAGE])
    elsewhere = Problem(key="Other::judge: page title", source=ProblemSource.JUDGE, level="page", severity=3,
                        detail="no title", pages=["Other"])
    state = state.model_copy(update={
        "measured": ["derived", "validator", "model", "desktop", "engine", "data", "judge"],
        "findings": [derived], "problems": [*state.problems, elsewhere],
        "shots": {PAGE: PageShot(page_id=page_id, path=str(png), loading=[PAGE])}, **more,
    })
    return state, page_id


def _answer(**more) -> str:
    return json.dumps({
        "intent": "Compare monthly sales by category, split by whether orders were profitable.",
        "elements": [{"element": "page", "purpose": "the trend per category", "doing_its_job": False, "note": "one colour"}],
        "previous": [{"key": COLOUR, "still": True, "severity": 1, "note": "still one colour, the split is gone"}],
        "findings": [
            {"element": "page", "aspect": "axis", "severity": 4, "note": "no axis title"},
            {"element": "page", "aspect": "fields", "severity": 2, "note": "by day, not by month"},  # measured exactly
            {"element": "page", "aspect": "sparkle", "severity": 2, "note": "not an aspect"},
        ],
        "score": 6, "summary": "Close, but the colour split is missing.", **more,
    })


def test_the_judge_reviews_each_captured_page_and_rates_what_it_finds(book1_sheets_twb, tmp_path, fake_chat):
    """judge_pages: the captured page is judged with its context; an earlier finding still there
    keeps its key, at the more severe of its two ratings (the owner's decision); a finding an exact
    check measures is dropped; a page not captured again keeps its judge problems as they were."""

    state, page_id = _to_judge(book1_sheets_twb, tmp_path, agent_summary="the agent's own account")
    chat = fake_chat(_answer())

    update = nodes.judge_pages(state, SimpleNamespace(context=MigrationContext(chat_model=chat)))

    found = {p.key: p for p in update["findings"]}
    assert set(found) == {f"{PAGE}::fields[Order Date:month]", "Other::judge: page title", COLOUR, f"{PAGE}::judge: page axis"}
    assert (found[COLOUR].severity, found[COLOUR].detail) == (1, "still one colour, the split is gone")  # made worse: shows
    assert (found[f"{PAGE}::judge: page axis"].severity, found[f"{PAGE}::judge: page axis"].soft) == (4, True)
    assert found["Other::judge: page title"].severity == 3  # copied, not re-rated
    assert update["judge_scores"][PAGE] == 6 and update["intents"][PAGE].startswith("Compare monthly sales")
    assert update["unmeasured"] == []
    line = next(i for i in update["issues"] if i.object_name == PAGE)
    assert line.message == f"Judge: 6/10 against Tableau (captured while '{PAGE}' still loading); 2 finding(s) (S1: 1, S4: 1)."

    texts = "\n".join(b["text"] for b in chat.prompts[-1] if b["type"] == "text")
    assert "- E1: page colour (severity 2): no colour split" in texts  # to verify, by its reference
    assert "fields[Order Date:month]: bound: ['Order Date']" in texts  # already known
    assert "still loading" in texts and "the agent's own account" not in texts  # independent of the agent
    record = json.loads((Path(state.out_dir) / ".refine" / "judge" / "round-0" / f"{page_id}.json").read_text(encoding="utf-8"))
    assert record["intent"] and record["elements"][0]["element"] == "page"
    assert any("already measured by the check 'fields[Order Date:month]'" in d for d in record["dropped"])
    assert any("aspect or severity not usable" in d for d in record["dropped"])
    assert record["earlier_findings_given"] == {"E1": COLOUR} and record["answer"]["score"] == 6  # as it answered


def test_what_the_judge_doesnt_answer_isnt_measured(book1_sheets_twb, tmp_path, fake_chat):
    """An earlier finding it didn't answer is carried over by its key; a page whose judgement
    can't be read isn't measured at all. Neither is found again nor resolved."""

    state, _ = _to_judge(book1_sheets_twb, tmp_path)

    silent = nodes.judge_pages(state, SimpleNamespace(context=MigrationContext(chat_model=fake_chat(_answer(previous=[])))))
    assert silent["unmeasured"] == [COLOUR] and COLOUR not in {p.key for p in silent["findings"]}

    garbled = nodes.judge_pages(state, SimpleNamespace(context=MigrationContext(chat_model=fake_chat("no JSON here"))))
    assert garbled["unmeasured"] == [f"{PAGE}::judge:"] and PAGE not in garbled.get("judge_scores", {})
    assert next(i for i in garbled["issues"] if i.object_name == PAGE).message.startswith("Not judged: unreadable judgement")


def test_nothing_is_judged_while_desktop_cant_measure(book1_sheets_twb, tmp_path):
    state, _ = _to_judge(book1_sheets_twb, tmp_path, measured=["derived", "validator", "model", "desktop"])
    chat = SimpleNamespace(invoke=lambda _messages: pytest.fail("judged while Desktop refuses the project"))

    assert nodes.judge_pages(state, SimpleNamespace(context=MigrationContext(chat_model=chat))) == {"issues": []}


def test_the_agent_is_given_its_pages_intent_and_slow_visuals_as_context(book1_sheets_twb, tmp_path):
    from t2pbi.mapping.model_mapper import map_model
    from t2pbi.mapping.report import MigrationReport
    from t2pbi.refine.model_files import ModelFiles
    from t2pbi.refine.report_files import ReportFiles

    state = _written(book1_sheets_twb, tmp_path)
    state = state.model_copy(update={"model": map_model(state.workbook, MigrationReport()).model, "load_times": {
        "Sales by Category::visual 'Totals'": "its query took about 42 s in Desktop's model engine",
        "Other::visual 'x'": "elsewhere",
    }, "intents": {"Sales by Category": "Compare monthly sales by category."}})
    target = Problem(key=COLOUR, source=ProblemSource.JUDGE, level="page", severity=2)
    project = Path(state.pbip_path).parent

    sections, _ = nodes._round_evidence(state, [target], ReportFiles(project), ModelFiles(project))

    page = dict(sections)["Page 'Sales by Category'"]
    assert page.startswith("What the page is for (the visual judge's reading of the Tableau original): "
                           "Compare monthly sales by category.")
    assert "Slow to load in Power BI Desktop (context" in page
    assert "- visual 'Totals': its query took about 42 s in Desktop's model engine" in page and "elsewhere" not in page


def _edit(text: str, change) -> dict:
    """A file the agent read, changed by ``change`` (which edits the parsed JSON in place), as the
    agent sends it back: a JSON object."""

    data = json.loads(text)
    change(data)
    return data


def _literal(value: str) -> dict:
    return {"expr": {"Literal": {"Value": value}}}


def _title(title: str):
    def change(visual: dict) -> None:
        visual["visual"]["visualContainerObjects"]["title"][0]["properties"]["text"] = _literal(f"'{title}'")
    return change


def _drop_role(role: str):
    return lambda visual: visual["visual"]["query"]["queryState"].pop(role)


def _orders_tmdl(project_dir: Path) -> str:
    return (next(project_dir.glob("*.SemanticModel")) / "definition" / "tables" / "Orders.tmdl").read_text(encoding="utf-8")


def _refuses_a_cycle(project_dir: Path) -> str | None:
    """Desktop as it behaves on two calculated columns that transition context in one table."""

    transitions = [line for line in _orders_tmdl(project_dir).splitlines() if "'Cycle " in line and "CALCULATE(" in line]
    return "Issues were found" if len(transitions) >= 2 else None


def _first_pass_with_a_cycle(monkeypatch) -> None:
    """The first pass writes two context-transition columns in Orders: a project Desktop refuses."""

    from t2pbi.refine.model_files import ModelFiles

    written = nodes.assemble_pbip

    def with_a_cycle(*args, **kwargs):
        pbip = written(*args, **kwargs)
        model = ModelFiles(Path(pbip).parent)
        for name in ("Cycle A", "Cycle B"):
            model.write_object("Orders", f"column '{name}' = CALCULATE(SUM('Orders'[Sales]))\n\tdataType: double")
        return pbip

    monkeypatch.setattr(nodes, "assemble_pbip", with_a_cycle)


def _desktop_says_cycle(monkeypatch) -> None:
    said = nodes.DesktopRefusal(
        title="Issues were found", objects=["Orders[Cycle B]", "Orders[Cycle A]"],
        text="A circular dependency was detected: Orders[Cycle B], Orders[Cycle A], Orders[Cycle B].",
    )
    monkeypatch.setattr(nodes, "describe_refusal", lambda title, image, project_dir: said)


def _no_validators(monkeypatch) -> None:
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "validator_failures", lambda _path: {})
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])


KPI = "Key Performance Indicators"
RATIO = "(model)::untranslated: measure 'profit ratio'"
RATIO_DAX = "measure 'profit ratio' = DIVIDE(SUM('Orders'[Profit]), SUM('Orders'[Sales]))\n\tformatString: 0.0%"


def _no_data_while_blank(monkeypatch, out: Path) -> str:
    """Desktop's data facts, faked: the map shows no profit ratio while the measure is BLANK()."""

    fact = "profit ratio by geography::data: visual 'profit ratio by geography' value[profit ratio]"

    def data(_pid, _project, pages=None):
        blank = "measure 'profit ratio' = BLANK()" in _orders_tmdl(out)
        return ({fact: "Visual 'profit ratio by geography' shows no data for profit ratio."} if blank else {}), {}, None

    monkeypatch.setattr(nodes, "_data_facts", data)
    return fact


def test_a_round_fixes_a_cause_and_everything_it_caused(book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat,
                                                        fake_desktop):
    """One untranslated measure: a model problem, and a map with no data because of it. The agent
    translates the measure; the assessment after the round finds both resolved, and the round is
    one commit."""

    _no_validators(monkeypatch)
    out = tmp_path / "out"
    fact = _no_data_while_blank(monkeypatch, out)
    chat = scripted_agent_chat(scripts=[[
        ("write_model_object", {"table": "Orders", "tmdl": RATIO_DAX}),
        "CHANGED: translated profit ratio\nFIXED 1",
    ]])
    context = MigrationContext(chat_model=chat, refine=True, max_rounds=1, round_size=1, max_translation_attempts=1)

    visited, state = _run(book1_sheets_twb, out, context)

    assert visited[visited.index("prepare_workspace"):] == [
        "prepare_workspace", "assess", "judge_pages", "reconcile",
        "plan_round", "fix_round", "sync_desktop", "assess", "judge_pages", "reconcile", "finalize_refine", "write_handover",
    ]
    start, first = state.rounds
    assert {RATIO, fact} <= set(start.open)  # found at the start
    assert first.targets == [RATIO]  # the most severe, on the most pages
    assert set(first.resolved) >= {RATIO, fact}
    assert first.said == {RATIO: ("FIXED", "")}  # the agent's report, kept with the round
    assert any(path.endswith("Orders.tmdl") for path in first.changed)  # and what the round changed
    assert "1. S1 model (model)::untranslated: measure 'profit ratio'" in chat.briefs[0]
    assert "Tableau computes (an aggregate): sum([Profit])/sum([Sales])" in chat.briefs[0]
    assert "The translator's rules:" in chat.briefs[0]
    log = [subject for _sha, subject in Workspace(state.pbip_path).log()]
    assert log == ["Round 1: translated profit ratio", "Baseline: deterministic migration"]
    assert state.final_round == 1
    assert fake_desktop.opened == [100, 101]  # once for the first pass, once after the round


def test_a_regression_is_listed_and_the_run_ends_on_the_latest_build(book1_sheets_twb, tmp_path, monkeypatch,
                                                                     scripted_agent_chat, first_pass_without,
                                                                     fake_desktop):
    """The round is kept, regression and all, as its own commit: the regression is a new problem.
    Rounds aren't scored (the owner's decision, 2026-12-09): the project opens and validates after
    the round, so the run ends on it, and the regression is left open for the report."""

    _no_validators(monkeypatch)
    first_pass_without(titles=[KPI])
    out = tmp_path / "out"
    chat = scripted_agent_chat(scripts=[[
        ("read_visual", {"visual": KPI, "page_name": KPI}),
        ("write_visual", lambda r: {"visual": KPI, "page_name": KPI, "content": _edit(r[-1], _drop_role("Values"))}),
        "CHANGED: removed the table's fields\nTRIED 1: tidied the visual",
    ]])
    context = MigrationContext(chat_model=chat, refine=True, max_rounds=1, max_translation_attempts=1)

    visited, state = _run(book1_sheets_twb, out, context)

    _start, first = state.rounds
    assert first.new and all(k.startswith(f"{KPI}::") for k in first.new)
    log = [subject for _sha, subject in Workspace(state.pbip_path).log()]
    assert log == ["Round 1: removed the table's fields", "Baseline: deterministic migration"]  # nothing restored
    assert state.final_round == 1 and Workspace(state.pbip_path).diff() == ""
    from t2pbi.fidelity import read_project

    assert "Values" not in read_project(out).page(KPI).visuals[0].roles  # the round's build
    still_open = [i.message for i in state.issues if i.message.startswith("Still open:")]
    assert any(k.split("::", 1)[1] in m for k in first.new for m in still_open)  # reported
    assert visited[-1] == "write_handover"


def test_a_last_round_that_breaks_the_project_is_undone(book1_sheets_twb, tmp_path, monkeypatch,
                                                         scripted_agent_chat, first_pass_without, fake_desktop):
    """The project ends on the latest round that opens and validates: a last round that leaves a
    validator error (S0) is undone, its commit kept in the history."""

    from t2pbi.fidelity import read_project

    _no_validators(monkeypatch)
    first_pass_without(titles=[KPI])

    def validators(path):  # a validator error while the KPI table has lost its fields (round 2's doing)
        table = read_project(Path(path).parent).page(KPI).visuals[0]
        return {} if "Values" in table.roles else {f"{KPI}::validator: visual 'x': PBIR_ROLE": "a required role is empty"}

    monkeypatch.setattr(nodes, "validator_failures", validators)
    chat = scripted_agent_chat(scripts=[
        [("read_visual", {"visual": KPI, "page_name": KPI}),
         ("write_visual", lambda r: {"visual": KPI, "page_name": KPI,
                                     "content": _edit(r[-1], _title("Executive Overview - Profitability"))}),
         "CHANGED: set the title\nFIXED 1"],
        [("read_visual", {"visual": KPI, "page_name": KPI}),
         ("write_visual", lambda r: {"visual": KPI, "page_name": KPI, "content": _edit(r[-1], _drop_role("Values"))}),
         "CHANGED: removed the table's fields"],
    ])
    context = MigrationContext(chat_model=chat, refine=True, max_rounds=2, max_translation_attempts=1)

    _visited, state = _run(book1_sheets_twb, tmp_path / "out", context)

    assert [r.round for r in state.rounds] == [0, 1, 2] and state.final_round == 1
    log = [subject for _sha, subject in Workspace(state.pbip_path).log()]
    assert log[0].startswith("Final: round 1, the latest that opens and validates (round 2 doesn't)")
    assert log[1].startswith("Round 2:") and log[2].startswith("Round 1:")  # the history is kept
    assert "Values" in read_project(Path(state.pbip_path).parent).page(KPI).visuals[0].roles  # round 1's files


def test_a_problem_the_agent_skips_with_a_reason_is_set_aside(book1_sheets_twb, tmp_path, monkeypatch,
                                                              scripted_agent_chat, first_pass_without, fake_desktop):
    _no_validators(monkeypatch)
    first_pass_without(titles=[KPI])
    out = tmp_path / "out"
    chat = scripted_agent_chat(scripts=[
        [("write_model_object", {"table": "Orders", "tmdl": RATIO_DAX}),
         "CHANGED: translated profit ratio\nFIXED 1\nSKIPPED 2: needs a calculation Tableau does per mark"],
        ["NO CHANGE: nothing more"],
    ])
    context = MigrationContext(chat_model=chat, refine=True, max_rounds=2, round_size=2, max_translation_attempts=1)

    _visited, state = _run(book1_sheets_twb, out, context)

    first = state.rounds[1]
    skipped = first.targets[1]
    assert first.parked == [skipped]
    problem = next(p for p in state.problems if p.key == skipped)
    assert (problem.status, problem.note) == ("parked", "skipped: needs a calculation Tableau does per mark")
    assert skipped not in state.rounds[2].targets  # the next round reaches other problems
    assert "Set aside, don't retry:" in chat.briefs[1] and skipped in chat.briefs[1]


def test_a_project_desktop_refuses_is_the_first_problem_and_fixed_in_round_one(book1_sheets_twb, tmp_path, monkeypatch,
                                                                              scripted_agent_chat, fake_desktop):
    """Desktop refuses the first pass: that is the S0 problem, round 1 makes the project open (the
    agent tries it in Desktop), and the assessment after the round measures the pages with Desktop."""

    _no_validators(monkeypatch)
    _first_pass_with_a_cycle(monkeypatch)
    _desktop_says_cycle(monkeypatch)
    fake_desktop.refuses = _refuses_a_cycle
    out = tmp_path / "out"
    fact = _no_data_while_blank(monkeypatch, out)
    chat = scripted_agent_chat(scripts=[
        [("open_in_desktop", {}),
         ("write_model_object", {"table": "Orders", "tmdl": "column 'Cycle B' = 'Orders'[Sales] * 2\n\tdataType: double"}),
         ("write_model_object", {"table": "Orders", "tmdl": "column 'Cycle A' = 'Orders'[Sales] * 3\n\tdataType: double"}),
         ("open_in_desktop", {}),
         "CHANGED: computed Cycle A and Cycle B from the row\nFIXED 1"],
        ["NO CHANGE: verification"],
    ])
    context = MigrationContext(chat_model=chat, refine=True, max_rounds=2, round_size=1, max_translation_attempts=1)

    _visited, state = _run(book1_sheets_twb, out, context)

    start, first = state.rounds[:2]
    assert not start.opened and start.open[0] == "(project)::opens in Desktop"
    assert first.targets == ["(project)::opens in Desktop"] and "(project)::opens in Desktop" in first.resolved
    assert first.opened and fact in first.new  # visible now that Desktop opens it
    assert "Power BI Desktop refuses the project" in chat.briefs[0]
    assert "column 'Cycle A' = CALCULATE(SUM('Orders'[Sales]))" in chat.briefs[0]
    assert any(r.startswith("Desktop still refuses it: A circular dependency") for r in chat.tool_results)
    assert any(r.startswith("Desktop opens the project now.") for r in chat.tool_results)
    assert state.final_round in (1, 2) and "CALCULATE" not in _orders_tmdl(out)


def test_a_project_still_refused_at_the_end_is_an_error(book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat,
                                                        fake_desktop):
    _no_validators(monkeypatch)
    _first_pass_with_a_cycle(monkeypatch)
    _desktop_says_cycle(monkeypatch)
    fake_desktop.refuses = _refuses_a_cycle
    chat = scripted_agent_chat(scripts=[["NO CHANGE: can't tell which column to change\nTRIED 1: read both columns"]])
    context = MigrationContext(chat_model=chat, refine=True, max_rounds=2, max_translation_attempts=1)

    result = migrate(book1_sheets_twb, tmp_path, context)

    assert any(e.startswith("(project)::opens in Desktop") for e in result.errors)  # exit 1
    messages = [i.message for i in result.report.issues if i.stage == "refine"]
    assert any(m.startswith("The project still doesn't open in Power BI Desktop") for m in messages)
    assert fake_desktop.opened == []


def test_a_desktop_lost_after_a_round_ends_on_the_round_before(book1_sheets_twb, tmp_path, monkeypatch,
                                                                    scripted_agent_chat, fake_desktop):
    """Desktop can't be used after the round: the round can't be assessed, so it isn't kept; the
    project ends on the start's files."""

    _no_validators(monkeypatch)
    out = tmp_path / "out"
    fake_desktop.unavailable = lambda _dir: "Desktop has shown the dialog 'Sign in' for 60s" if fake_desktop.opened else None
    chat = scripted_agent_chat(scripts=[[("write_model_object", {"table": "Orders", "tmdl": RATIO_DAX}),
                                         "CHANGED: translated profit ratio"]])
    context = MigrationContext(chat_model=chat, refine=True, max_rounds=3, max_translation_attempts=1)

    visited, state = _run(book1_sheets_twb, out, context)

    assert visited[visited.index("fix_round"):] == ["fix_round", "sync_desktop", "finalize_refine", "write_handover"]
    assert state.desktop_status == "unavailable" and state.final_round == 0
    assert "measure 'profit ratio' = BLANK()" in _orders_tmdl(out)  # the unassessed round was undone
    assert any(i.message.startswith("Refinement stopped after round 1") for i in state.issues)


NO_ANSWER = "2 model call(s) in a row got no answer (the last: ModelTimeoutError: Request timed out.)"


def test_an_llm_that_stops_answering_stops_the_first_pass_before_the_project_is_written(book1_sheets_twb, tmp_path,
                                                                                         unavailable_chat):
    """Fail loudly (the owner's decision, 2026-12-08): two calls in a row with no answer trip the
    breaker, the translator's later calls never reach the model, and the run ends with no project."""

    chat = unavailable_chat()
    visited, state = _run(book1_sheets_twb, tmp_path / "out",
                          MigrationContext(chat_model=chat, run_output_validation=False, use_desktop=False))

    assert visited[-3:] == ["translate_expressions", "validate_expressions", "stop_without_llm"]
    assert "map_visuals" not in visited
    assert chat.calls == 2  # the rest were stopped by the breaker: no more waiting
    assert state.llm_stopped == NO_ANSWER
    assert not list(tmp_path.rglob("*.pbip"))

    result = migrate(book1_sheets_twb, tmp_path / "again",
                     MigrationContext(chat_model=unavailable_chat(), run_output_validation=False, use_desktop=False))
    assert result.stopped == NO_ANSWER and result.pbip_path is None
    assert any(e.startswith(f"llm LLM: The LLM (Azure OpenAI) isn't answering: {NO_ANSWER}") for e in result.errors)


def test_the_routers_stop_once_the_llm_stopped_answering():
    from t2pbi.llm import LLMBreaker

    tripped = LLMBreaker()
    tripped.reason = NO_ANSWER
    lost = SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), llm_breaker=tripped))
    answering = SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat()))
    state = MigrationState(input_path="x.twb", out_dir="out")

    assert nodes.route_after_expression_validation(state, lost) == "llm_lost"
    assert nodes.route_after_visuals(state, lost) == "llm_lost"
    assert nodes.route_rounds(state, lost) == "llm_lost"
    assert nodes.route_after_visuals(state, answering) == "done"
    assert nodes.route_after_llm_stop(state) == "end"  # no project yet: the first pass
    assert nodes.route_after_llm_stop(state.model_copy(update={"pbip_path": "out/x.pbip"})) == "finalize"
    assert MigrationContext(chat_model=None).llm_breaker is not MigrationContext(chat_model=None).llm_breaker


def test_an_llm_lost_in_refinement_ends_on_the_latest_sound_round(book1_sheets_twb, tmp_path, monkeypatch,
                                                                  scripted_agent_chat, fake_desktop):
    """The first-pass project is written and opens: refinement stops, the round the LLM was lost in
    is still measured (by everything but the judge) and committed, and the run ends on its latest
    round that opens and validates, with the reason as its error."""

    from langchain_core.exceptions import ModelTimeoutError
    from langchain_core.messages import SystemMessage

    from t2pbi.llm import LLMBreaker
    from t2pbi.refine.agent import SYSTEM_PROMPT

    class AgentUnanswered(scripted_agent_chat):
        def _generate(self, messages, *args, **kwargs):
            if messages and isinstance(messages[0], SystemMessage) and messages[0].content == SYSTEM_PROMPT:
                raise ModelTimeoutError("Request timed out.")
            return super()._generate(messages, *args, **kwargs)  # the translator: an empty answer

    _no_validators(monkeypatch)
    context = MigrationContext(chat_model=AgentUnanswered(scripts=[]), refine=True, max_rounds=3,
                               max_translation_attempts=1, llm_breaker=LLMBreaker(threshold=1))

    visited, state = _run(book1_sheets_twb, tmp_path / "out", context)

    assert visited[visited.index("fix_round"):] == [
        "fix_round", "sync_desktop", "assess", "judge_pages", "reconcile", "stop_without_llm", "finalize_refine", "write_handover"]
    assert state.llm_stopped == "1 model call(s) in a row got no answer (the last: ModelTimeoutError: Request timed out.)"
    assert [r.round for r in state.rounds] == [0, 1] and state.final_round == 1
    stop = [i for i in state.issues if i.stage == "llm"]  # once: finalize_refine doesn't repeat it
    assert len(stop) == 1 and stop[0].severity is IssueSeverity.ERROR
    assert stop[0].message.endswith("Refinement stopped; the project ends on its latest round that opens and validates.")
    assert fake_desktop.opened[-1] in fake_desktop.closed


def test_a_validator_error_left_by_the_first_pass_is_the_first_problem(book1_sheets_twb, tmp_path, monkeypatch,
                                                                      scripted_agent_chat, fake_desktop):
    """S0 before anything else: a misspelt field the reference check reports. Fixed in round 1, it
    is no error at the end, though the first pass's report still says so."""

    from t2pbi.refine import review

    for module in (nodes, review):
        monkeypatch.setattr(module, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(review, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])
    original, misspelt = nodes.assemble_pbip, {}

    def assemble_with_a_typo(*args, **kwargs):
        pbip = original(*args, **kwargs)
        for page_json in Path(pbip).parent.glob("*.Report/definition/pages/*/page.json"):
            if json.loads(page_json.read_text(encoding="utf-8"))["displayName"] == KPI:
                visual_json = next(page_json.parent.glob("visuals/*/visual.json"))
                data = json.loads(visual_json.read_text(encoding="utf-8"))
                field = data["visual"]["query"]["queryState"]["Values"]["projections"][0]["field"]
                column = field.get("Aggregation", {}).get("Expression", field).get("Column") or field["Measure"]
                misspelt["name"] = column["Property"]
                column["Property"] += "x"
                visual_json.write_text(json.dumps(data), encoding="utf-8")
        return pbip

    monkeypatch.setattr(nodes, "assemble_pbip", assemble_with_a_typo)

    def respell(results):
        name = misspelt["name"]
        return {"visual": KPI, "page_name": KPI, "content": json.loads(results[-1].replace(f'"{name}x"', f'"{name}"'))}

    chat = scripted_agent_chat(scripts=[[("read_visual", {"visual": KPI, "page_name": KPI}), ("write_visual", respell),
                                         "CHANGED: fixed the misspelt field\nFIXED 1"]])
    context = MigrationContext(chat_model=chat, refine=True, max_rounds=1, round_size=1, max_translation_attempts=1)

    result = migrate(book1_sheets_twb, tmp_path, context)

    typo = f"[{misspelt['name']}x]"
    assert any(i.stage == "pbir" and typo in i.message for i in result.report.issues if i.severity is IssueSeverity.ERROR)
    assert f"1. S0 page {KPI}::validator: visual 'Executive Overview - Profitability'" in chat.briefs[0]
    assert not [e for e in result.errors if "validator:" in e or e.startswith("pbir")]  # fixed in round 1


def test_a_round_commit_message_fits_git_conventions():
    short = nodes._round_message(RoundOutcome(round=1, summary="set the title", resolved=["P::title"]))
    assert short == "Round 1: set the title\n\nResolved: P::title"
    assert nodes._round_message(RoundOutcome(round=2, summary="no change")) == "Round 2: no change"
    summary = "switched to a stacked area chart, set the title and added Profit to the tooltips of the visual"
    subject, _, body = nodes._round_message(RoundOutcome(round=12, summary=summary)).partition("\n\n")
    assert len(subject) <= 72 and subject.endswith("…")
    assert body.startswith(summary)


def test_the_agent_tries_the_project_in_desktop_a_few_times_per_round(superstore_twb, tmp_path, fake_desktop):
    state = _written(superstore_twb, tmp_path)
    fake_desktop.refuses = lambda _dir: "Issues were found" if len(fake_desktop.opened) == 0 and not tried else None
    tried: list[str] = []
    probe = nodes._desktop_probe(state, 2)

    tried.append(probe())
    tried.append(probe())
    tried.append(probe())

    assert tried[0].startswith("Desktop still refuses it: Desktop showed 'Issues were found'") and tried[0].endswith("(1 try left)")
    assert tried[1] == "Desktop opens the project now. (0 tries left)"
    assert tried[2] == "No tries left in this round. Finish: the assessment after the round opens the project itself."
    assert fake_desktop.opened == fake_desktop.closed == [100]  # each try's Desktop is closed again


def test_check_issues_says_which_targets_it_can_check_from_the_files():
    """A judge's finding can't be checked from the files: the check must say so, not report it
    as passing (an agent took "none failing" for fixed and skipped the judge's problems)."""

    def problem(key: str, source: ProblemSource) -> Problem:
        return Problem(key=key, source=source, level="page", severity=2, pages=["P"])

    targets = [problem("(model)::untranslated: measure 'x'", ProblemSource.MODEL), problem("P::title", ProblemSource.DERIVED),
               problem("P::judge:colour", ProblemSource.JUDGE)]

    said = nodes._check_report(targets, {"P::title": "got 'P'", "Q::sort": "no sort"}, {"P::title"})

    judge_line = ("- 3. P::judge:colour: can't be checked from the files (judge); it is measured after the round, "
                  "so this check says nothing about it.")
    assert said.splitlines() == [
        "The round's problems:",
        "- 1. (model)::untranslated: measure 'x': passes now",
        "- 2. P::title: still failing",
        judge_line,
        "Failing now, and not at the last assessment:",
        "- Q::sort: no sort",
    ]


# --------------------------------------------------------------------------- the layout stage


def _with_screenshot(tmp_path: Path, page: str) -> Path:
    from PIL import Image

    folder = tmp_path / "screenshots" / page
    folder.mkdir(parents=True)
    Image.new("RGB", (40, 30), (255, 255, 255)).save(folder / "view.png")
    return folder.parent


def test_the_layout_stage_runs_before_each_assessment_on_the_pages_changed(
    book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, fake_desktop,
):
    """Round 0: the layout agent looks at the page, resizes a visual and leaves what it can't fix;
    nothing is committed until reconcile, whose round-0 commit holds the layout. Round 1 changes
    nothing on the page: no layout stage. Round 2 changes it: the stage looks again, and its
    leftover, gone, is resolved (DEVLOG 2026-12-09, a layout stage)."""

    from t2pbi.desktop.capture import Capture

    _no_validators(monkeypatch)
    unsettled = Capture(tmp_path / "x.png", settled=False, shots=5, change=0.1, reason="moving")
    monkeypatch.setattr(nodes, "PageCapturer", FakeCapturer({PAGE: unsettled}))  # the judge doesn't look

    def wider(results):
        return {"visual": PAGE, "page_name": PAGE,
                "content": _edit(results[-1], lambda v: v["position"].update({"width": v["position"]["width"] + 10}))}

    chat = scripted_agent_chat(
        scripts=[["NO CHANGE: nothing to do on round 1"],
                 [("read_visual", {"visual": PAGE, "page_name": PAGE}), ("write_visual", wider), "CHANGED: wider"]],
        layout_scripts=[
            [("set_position", {"visual": PAGE, "x": 10, "y": 10, "width": 600, "height": 400}),
             ("leave", {"visual": PAGE, "aspect": "clipped", "severity": 3, "why": "its axis labels are cut"}),
             "CHANGED: made the chart bigger"],
            ["NO CHANGE: it reads now"],
        ],
    )
    context = MigrationContext(chat_model=chat, refine=True, max_rounds=2, round_size=1, max_translation_attempts=1,
                               reference_images=str(_with_screenshot(tmp_path, PAGE)))

    visited, state = _run(book1_sheets_twb, tmp_path / "out", context)

    refine = visited[visited.index("prepare_workspace"):]
    assert refine[:3] == ["prepare_workspace", "fix_layout", "assess"]
    syncs = [i for i, step in enumerate(refine) if step == "sync_desktop"]
    assert [refine[i + 1] for i in syncs] == ["assess", "fix_layout"]  # round 1 left the page alone; round 2 didn't
    assert len(chat.layout_briefs) == 2 and f"Page '{PAGE}'" in chat.layout_briefs[0]
    # Its second look is told what it left on the first, under the key it keeps.
    assert "What you left on earlier looks" not in chat.layout_briefs[0]
    assert f"- S3 layout-left: visual '{PAGE}' (open): clipped: its axis labels are cut" in chat.layout_briefs[1]

    workspace = Workspace(state.pbip_path)
    subjects = [subject for _sha, subject in workspace.log()]
    assert subjects[-2:] == ["Round 0: layout of the first pass", "Baseline: deterministic migration"]
    assert not any(s.startswith("Layout") for s in subjects)  # the stage itself never commits
    round_0 = state.rounds[0]
    assert round_0.commit != state.refine_baseline and any(f.endswith("visual.json") for f in round_0.changed)

    left = f"{PAGE}::layout-left: visual '{PAGE}'"
    problem = next(p for p in state.problems if p.key == left)
    assert (problem.source, problem.soft, problem.severity, problem.status) == (ProblemSource.LAYOUT, True, 3, "resolved")
    assert left in state.rounds[0].open and left in state.rounds[1].open  # carried over by round 1
    assert left in state.rounds[2].resolved
    assert fake_desktop.reloads == [100]  # once, after round 0's layout: never right after an open


def test_the_layout_route():
    """Layout first while Desktop shows the project and a page it looks after changed since it
    last looked; otherwise straight to the assessment. After it: reopen Desktop if it couldn't
    reload the report, stop if the LLM stopped answering."""

    from t2pbi.llm.breaker import LLMBreaker

    project = Path(__file__).parent  # no .Report here: pages are faked below
    state = MigrationState(input_path="x", out_dir="y", pbip_path=str(project / "x.pbip"), desktop_status="open",
                           references={"viz": ["a.png"]})
    page = SimpleNamespace(display_name="viz", name="p1")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(nodes, "read_project", lambda _dir: SimpleNamespace(pages=[page]))
        mp.setattr(nodes, "page_fingerprint", lambda _dir, page_id: "v2")
        assert nodes.route_layout(state) == "layout"  # never looked at
        assert nodes.route_layout(state.model_copy(update={"layout_seen": {"viz": "v2"}})) == "measure"
        assert nodes.route_layout(state.model_copy(update={"layout_seen": {"viz": "v1"}})) == "layout"
        assert nodes.route_layout(state.model_copy(update={"references": {}})) == "measure"  # not its page
        assert nodes.route_layout(state.model_copy(update={"desktop_status": "refused"})) == "measure"
        assert nodes.route_after_sync(state.model_copy(update={"desktop_status": "unavailable"})) == "lost"

    runtime = SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat()))
    assert nodes.route_after_layout(state, runtime) == "measure"
    assert nodes.route_after_layout(state.model_copy(update={"desktop_stale": True}), runtime) == "reopen"
    breaker = LLMBreaker()
    breaker.reason = "no answer"
    lost = SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), llm_breaker=breaker))
    assert nodes.route_after_layout(state, lost) == "llm_lost"


def test_the_layout_stages_leftovers_count_only_in_the_assessment_of_its_round(book1_sheets_twb, tmp_path, fake_desktop,
                                                                              monkeypatch):
    """A leftover is the page's as the stage last saw it: in a later round's assessment (the stage
    didn't run, or didn't look at the page) it is carried over, never asserted again stale."""

    from t2pbi.desktop.capture import Capture

    state, context = _judging(book1_sheets_twb, tmp_path, PAGE)
    monkeypatch.setattr(nodes, "PageCapturer", FakeCapturer({PAGE: Capture(tmp_path / "x.png", settled=False, shots=5,
                                                                         change=0.1, reason="moving")}))
    left = f"{PAGE}::layout-left: visual '{PAGE}'"
    state = state.model_copy(update={"layout_findings": {left: (3, "cut")}, "layout_looked": [PAGE], "layout_round": 0})

    now = nodes.assess(state, SimpleNamespace(context=context))
    later = nodes.assess(state.model_copy(update={"round": 1}), SimpleNamespace(context=context))

    assert any(p.key == left for p in now["findings"]) and f"{PAGE}::layout-left: " not in now["unmeasured"]
    assert not any(p.key == left for p in later["findings"]) and f"{PAGE}::layout-left: " in later["unmeasured"]
    assert "layout" in now["measured"]
