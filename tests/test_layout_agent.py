"""The layout agent (refine.layout_agent): it changes positions and formatting only, sees its looks
as pictures in the conversation, and leaves what it can't fix under keys code builds."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from PIL import Image

from t2pbi.desktop.look import Look
from t2pbi.fidelity.project import read_project
from t2pbi.refine.layout import check_page
from t2pbi.refine.layout_agent import (
    LayoutSession,
    build_layout_brief,
    layout_only,
    run_layout_agent,
)
from t2pbi.refine.report_files import ReportFiles

TABLE = {
    "name": "t1",
    "position": {"x": 0, "y": 0, "width": 268, "height": 49, "z": 0},
    "visual": {
        "visualType": "tableEx",
        "query": {"queryState": {"Values": {"projections": [{"field": {"Column": {
            "Expression": {"SourceRef": {"Entity": "HR"}}, "Property": "Score"}}}]}}},
        "visualContainerObjects": {"title": [{"properties": {"text": {"expr": {"Literal": {"Value": "'Job Satisfaction'"}}}}}]},
    },
    "annotations": [{"name": "t2pbi.sheet", "value": "Job Satisfaction"}],
}


def _project(tmp_path: Path) -> Path:
    page = tmp_path / "B.Report" / "definition" / "pages" / "p1"
    (page / "visuals" / "t1").mkdir(parents=True)
    (page / "page.json").write_text(json.dumps({"name": "p1", "displayName": "viz", "width": 1450, "height": 950,
                                                "displayOption": "FitToPage"}), encoding="utf-8")
    (page / "visuals" / "t1" / "visual.json").write_text(json.dumps(TABLE), encoding="utf-8")
    return tmp_path


def test_only_layout_may_change():
    moved = copy.deepcopy(TABLE) | {"position": {"x": 10, "y": 0, "width": 268, "height": 120, "z": 5}}
    assert layout_only(TABLE, moved) is None
    styled = copy.deepcopy(TABLE)
    styled["visual"]["objects"] = {"values": [{"properties": {"fontSize": {"expr": {"Literal": {"Value": "8D"}}}}}]}
    assert layout_only(TABLE, styled) is None

    retyped = copy.deepcopy(TABLE)
    retyped["visual"]["visualType"] = "cardVisual"
    assert layout_only(TABLE, retyped) == '"visual.visualType"'
    refielded = copy.deepcopy(TABLE)
    refielded["visual"]["query"] = {}
    assert layout_only(TABLE, refielded) == '"visual.query"'
    assert layout_only(TABLE, copy.deepcopy(TABLE) | {"isHidden": True}) == '"isHidden"'
    assert layout_only(TABLE, copy.deepcopy(TABLE) | {"annotations": []}) == '"annotations"'
    renamed = copy.deepcopy(TABLE)
    renamed["visual"]["visualContainerObjects"]["title"][0]["properties"]["text"]["expr"]["Literal"]["Value"] = "'Other'"
    assert layout_only(TABLE, renamed) == "the title's text"
    bound = copy.deepcopy(TABLE)  # nor the measure a title comes from (it read as no title)
    bound["visual"]["visualContainerObjects"]["title"][0]["properties"]["text"]["expr"] = {
        "Measure": {"Expression": {"SourceRef": {"Entity": "Orders"}}, "Property": "Title"}}
    rebound = copy.deepcopy(bound)
    rebound["visual"]["visualContainerObjects"]["title"][0]["properties"]["text"]["expr"]["Measure"]["Property"] = "Other"
    assert layout_only(bound, rebound) == "the title's text"


def _png(path: Path) -> Path:
    Image.new("RGB", (40, 30), (200, 200, 200)).save(path)
    return path


def test_a_page_run_moves_sees_and_leaves(tmp_path, scripted_agent_chat):
    root = _project(tmp_path)
    files = ReportFiles(root)
    looks: list[tuple[str, list | None]] = []

    def look_at(page: str, visuals: list[str] | None) -> Look:
        looks.append((page, visuals))
        folder = tmp_path / f"look{len(looks)}"
        folder.mkdir()
        return Look(len(looks) + 1, page, _png(folder / "page.png"), {"t1": _png(folder / "t1.png")})

    def checks():
        return check_page(read_project(root).page("viz"))

    session = LayoutSession(page="viz", files=files, look_at=look_at, validate=list, checks=checks, max_looks=2, looks=1)
    retyped = copy.deepcopy(TABLE)
    retyped["visual"]["visualType"] = "cardVisual"
    chat = scripted_agent_chat(scripts=[], layout_scripts=[[
        ("layout_report", {}),
        ("set_position", {"visual": "Job Satisfaction", "x": 0, "y": 0, "width": 268, "height": 120}),
        ("look", {}),
        ("write_visual", {"visual": "t1", "content": retyped}),
        ("look", {}),
        ("leave", {"visual": "Job Satisfaction", "aspect": "needs-other-type", "severity": 1,
                   "why": "one row of counts: a card would show it"}),
        ("leave", {"visual": "t1", "aspect": "sparkle", "severity": 3, "why": "x"}),
        ("leave", {"visual": "t1", "aspect": "clipped", "severity": 3, "why": "its header is cut"}),
        "CHANGED: made the survey table tall enough for its row",
    ]])
    brief = build_layout_brief("viz", size=(1450, 950, "FitToPage"), purpose=None, tableau={}, visuals=["- t1"],
                               failing=checks(), references=[], first_look=None, look_labels={},
                               earlier=["- S3 layout-left: visual 'Job Satisfaction' (open): clipped: cut"],
                               listed=["- S2 judge: sheet 'Job Satisfaction' values (set aside): the counts differ"])

    run = run_layout_agent(chat, session, brief, max_steps=12)

    assert run.error is None and run.summary == "made the survey table tall enough for its row"
    assert "S2 layout: visual 'Job Satisfaction' too-small" in chat.layout_briefs[0]
    assert ("What you left on earlier looks (record again with leave what is still so after your work; what you "
            "don't record again counts as fixed):\n- S3 layout-left: visual 'Job Satisfaction' (open): clipped: cut"
            ) in chat.layout_briefs[0]
    assert ("The page's other problems, on the problem list already (don't record them):\n"
            "- S2 judge: sheet 'Job Satisfaction' values (set aside)") in chat.layout_briefs[0]
    results = chat.tool_results
    assert "visual 'Job Satisfaction' too-small" in results[0]  # layout_report
    assert results[1].startswith("Saved visual 't1'") and "Validation: no errors" in results[1]
    assert json.loads(files.read_visual("viz", "t1"))["position"]["height"] == 120
    assert looks == [("viz", [])]  # the checks pass now: nothing flagged to crop by default
    assert results[3].startswith("Refused: \"visual.visualType\" isn't layout")
    assert results[4].startswith("Refused: this page's 2 looks are used")
    assert results[6].startswith("Refused: aspect must be one of")
    # One record per visual, whatever its word for it: the more severe, both notes (S1 is code's).
    assert run.left == {"viz::layout-left: visual 'Job Satisfaction'":
                        (2, "needs-other-type: one row of counts: a card would show it; clipped: its header is cut")}
    assert results[7] == "Recorded: layout-left: visual 'Job Satisfaction'."
    assert (run.looks, run.saves) == (2, 1)

    # The look's pictures reached the model once, right after the look's answer.
    after_look = chat.layout_requests[3]
    pictures = [m for m in after_look if m.type == "human" and isinstance(m.content, list)
                and any(b.get("type") == "image_url" for b in m.content)]
    assert len(pictures) == 1 and after_look[-1] is pictures[0]
    assert sum(1 for b in pictures[0].content if b.get("type") == "image_url") == 2  # the page and one close-up
    assert after_look[-2].type == "tool" and "follow as pictures" in after_look[-2].content
