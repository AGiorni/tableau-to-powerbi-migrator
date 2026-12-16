"""Plain words for what a run is doing: the supervisor UI is consultant-ready (the owner's
decision, 2026-12-15), so it never shows a node's name where a sentence will do. The names stay one
click away (the activity feed's detail).

``tests/test_ui_words.py`` fails when a graph node has no plain name here.
"""

from __future__ import annotations

# Each graph node, as the run's current activity.
STEPS: dict[str, str] = {
    "ingest": "Reading the workbook",
    "unpack_extracts": "Unpacking the packaged data",
    "map_model": "Building the semantic model",
    "translate_expressions": "Translating calculations to DAX",
    "validate_expressions": "Checking the DAX",
    "map_visuals": "Mapping sheets to visuals",
    "stop_without_llm": "Stopping: the LLM isn't answering",
    "assemble": "Writing the Power BI project",
    "validate_tmdl": "Validating the model",
    "validate_pbir": "Validating the report",
    "open_desktop": "Opening the project in Power BI Desktop",
    "close_desktop": "Closing Power BI Desktop",
    "prepare_workspace": "Preparing the refinement",
    "fix_layout": "Layout agent arranging the pages",
    "assess": "Measuring the report",
    "judge_pages": "Comparing pages with Tableau",
    "reconcile": "Updating the problem list",
    "plan_round": "Choosing the problems for the round",
    "fix_round": "Agent fixing problems",
    "sync_desktop": "Reloading the report in Desktop",
    "finalize_refine": "Choosing the final round",
    "write_handover": "Writing the handover",
    "pause": "Paused",
    "recover": "Recovering after a stop",
    "extend_refine": "Adding rounds to a finished run",
}

# Who spent the money: a step's model calls, by what makes them.
SPENDERS: dict[str, str] = {
    "fix_round": "Agent rounds",
    "fix_layout": "Layout agent",
    "judge_pages": "Page judge",
    "translate_expressions": "Translator",
    "map_visuals": "Visual router",
}

# The stages of the first pass, in order, and the steps each covers.
FIRST_PASS: list[tuple[str, str, tuple[str, ...]]] = [
    ("read", "Read workbook", ("ingest", "unpack_extracts")),
    ("model", "Model", ("map_model",)),
    ("calcs", "Calculations", ("translate_expressions", "validate_expressions")),
    ("visuals", "Visuals", ("map_visuals",)),
    ("write", "Write and validate", ("assemble", "validate_tmdl", "validate_pbir")),
    ("desktop", "Desktop", ("open_desktop",)),
]

PAUSE_REASONS: dict[str, str] = {
    "budget": "Budget spent",
    "llm_lost": "The LLM stopped answering",
    "asked": "Paused at your request",
}

# Where a paused run goes on, or ends if told to finish (nodes._pause_points).
NEXT: dict[str, str] = {
    "translate_expressions": "translate the calculations still left",
    "map_visuals": "map the sheets to visuals",
    "assemble": "write the project as it is, the calculations left blank",
    "open_desktop": "start the refinement",
    "close_desktop": "end without refinement",
    "plan_round": "the next round",
    "sync_desktop": "reopen Desktop and assess the round",
    "finalize_refine": "end on the latest round that opens and validates",
}

STATUS: dict[str, str] = {
    "running": "Running",
    "paused": "Paused",
    "interrupted": "Cut off",
    "finished": "Finished",
    "failed": "Couldn't start",
    "unknown": "Not started",
}


def step(name: str) -> str:
    return STEPS.get(name, name.replace("_", " ").capitalize())


def spender(name: str) -> str:
    return SPENDERS.get(name, step(name))


def next_step(node: str | None) -> str:
    return NEXT.get(node or "", step(node or "")) if node else ""


# A finished run's hand-off (runs.Result): its headline, and what it made (runs.Deliverable).
RESULT: dict[str, str] = {
    "ready": "The Power BI project is ready",
    "no_llm": "The LLM stopped answering: the project is as far as the run got",
    "no_project": "The run ended without writing a project",
}

DELIVERABLES: dict[str, tuple[str, str]] = {
    "project": ("Power BI project", "Open it in Power BI Desktop and carry on from where the run ended."),
    "handover": ("Handover brief", ("For the developer who finishes it: what each page is for, the data and the "
                                    "model, what is still open and why.")),
    "problems": ("Problem ledger", ("Every problem found and what became of it, as a spreadsheet "
                                    "(problems.json beside it has the same).")),
    "data": ("Data snapshots", "The packaged data the project reads by its full path: leave this folder where it is."),
    "history": ("History", "A git repository: the first pass, then one commit per round."),
}


# More rounds on the problems the user picked (the owner's decision, 2026-12-15).
MORE_ROUNDS_PICKED = ("Works only on the problems you pick (one set aside goes back in the queue), and ends early "
                      "once each is resolved or set aside.")


def more_rounds_plan(open_: int, set_aside: int) -> str:
    """What more rounds of a finished run work on (the owner's rule, 2026-12-15): the open
    problems first, then the ones set aside."""

    def problems(n: int) -> str:
        return f"{n} problem{'s' if n != 1 else ''}"

    if open_ and set_aside:
        return (f"Works on the {problems(open_)} still open first; when none is left, retries the {set_aside} "
                "set aside.")
    if open_:
        return f"Works on the {problems(open_)} still open."
    return f"No problem is open: retries the {problems(set_aside)} set aside."
