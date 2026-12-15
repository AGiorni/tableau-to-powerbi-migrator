"""Power BI screenshots for the refinement loop: where the captures of the pages the judge looks
at go, what the judge is told about each, and which can be judged at all. Used only while Power BI
Desktop is open, and only for pages the user gave a screenshot of
(:func:`t2pbi.fidelity.references.match_screenshots`).

Files live in the run's work folder (``<out>/.refine/``), outside the project the workspace tracks:

- ``shots/<page id>.png`` — the page as it is at the last accepted commit;
- ``shots/<page id>.candidate.png`` — the page with the change under review;
- ``judge/round-<k>/<page id>.json`` — the judge's whole judgement of the page (refine.judge).
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from t2pbi.desktop.capture import Capture


def work_dir(out_dir: str | Path) -> Path:
    return Path(out_dir) / ".refine"


def shot_path(work: Path, page_id: str, candidate: bool = False) -> Path:
    return work / "shots" / f"{page_id}{'.candidate' if candidate else ''}.png"


def round_shot_path(work: Path, round_no: int, page_id: str) -> Path:
    """A copy of a page's capture as the assessment after round ``round_no`` saw it (0: the first
    assessment), kept for the supervisor UI: ``shot_path`` holds only the latest."""

    return work / "shots" / f"round-{round_no}" / f"{page_id}.png"


def judgement_path(work: Path, round_no: int, page_id: str) -> Path:
    return work / "judge" / f"round-{round_no}" / f"{page_id}.json"


class PageShot(BaseModel):
    """A page captured for the judge in this assessment (``assess`` captures, ``judge_pages``
    judges)."""

    page_id: str
    path: str
    # Visuals still loading when it was captured: the judge is told.
    loading: list[str] = Field(default_factory=list)
    # Captured in a Desktop opened on the page: it never held still in the run's Desktop.
    own_desktop: bool = False


def judgeable(capture: Capture) -> str | None:
    """Why a page's capture can't be judged, or None if it can. A picture that never settled
    would score at random; one where every visual was still loading shows nothing to judge."""

    if not capture.settled:
        return capture.reason or "its picture never settled"
    if capture.data_visuals and len(set(capture.loading)) >= capture.data_visuals:
        return "every visual on it was still loading when it was captured, so its picture shows nothing to judge"
    return None


def captured_where(shot: PageShot) -> str:
    """How the page was captured, when that matters to reading its judgement."""

    where = " (captured in a Desktop opened on the page: it never held still in the run's)" if shot.own_desktop else ""
    if shot.loading:
        where += f" (captured while {', '.join(repr(v) for v in shot.loading)} still loading)"
    return where
