"""Power BI screenshots for the refinement loop, and the visual judge's verdict on a page against
the user's Tableau screenshot of it. Used only while Power BI Desktop is open, and only for pages
the user gave a screenshot of (:func:`t2pbi.fidelity.references.match_screenshots`).

Files live in the run's work folder (``<out>/.refine/``), outside the project the workspace tracks:

- ``shots/<page id>.png`` — the page as it is at the last accepted commit;
- ``shots/<page id>.candidate.png`` — the page with the change under review.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from t2pbi.desktop.capture import Capture
from t2pbi.fidelity.expectations import SheetExpectation
from t2pbi.fidelity.visual import judge_sheet


def work_dir(out_dir: str | Path) -> Path:
    return Path(out_dir) / ".refine"


def shot_path(work: Path, page_id: str, candidate: bool = False) -> Path:
    return work / "shots" / f"{page_id}{'.candidate' if candidate else ''}.png"


@dataclass
class PageJudgement:
    score: int | None = None
    mismatches: list[tuple[str, str]] = field(default_factory=list)
    error: str | None = None
    # The page was captured in a Desktop opened on it: it never held still in the run's Desktop.
    own_desktop: bool = False
    # Visuals still loading when it was captured: the judge was told.
    loading: list[str] = field(default_factory=list)


def judge_page(
    chat_model: Any,
    capture: Capture,
    sheet: SheetExpectation,
    references: Sequence[Path],
    facts: Sequence[str] = (),
) -> PageJudgement:
    """Have the judge compare a page's capture (:class:`t2pbi.desktop.session.PageCapturer`) with
    the user's Tableau screenshots of the sheet, told ``facts`` about its data and which visuals
    were still loading. A page whose capture never settled isn't judged: its picture would score
    at random."""

    where = {"own_desktop": capture.own_desktop, "loading": capture.loading}
    if not capture.settled:
        return PageJudgement(error=capture.reason, **where)
    if capture.data_visuals and len(set(capture.loading)) >= capture.data_visuals:
        return PageJudgement(error="every visual on it was still loading when it was captured, so its "
                             "picture shows nothing to judge", **where)
    verdict = judge_sheet(chat_model, sheet, references, capture.path, facts, capture.loading)
    if verdict.error:
        return PageJudgement(error=verdict.error, **where)
    notes = [(name, verdict.criteria[name].get("note", "")) for name in verdict.mismatches]
    return PageJudgement(score=verdict.score, mismatches=notes, **where)
