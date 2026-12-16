"""Layout checks: is every visible visual on its page, big enough to show what it is, and clear of
the visuals drawn over it? Code's half of the layout stage (DEVLOG 2026-12-09, a layout stage).

The first HR attrition runs showed content that was present but couldn't be seen: tables 28 px
tall showing no row, which the judge called missing. These checks find what the files alone can
tell; what Desktop decides as it draws (an axis label cut, a value ellipsized, a scrollbar) only
the layout agent's look at the drawn page shows (t2pbi.refine.layout_agent).

Per visible visual (hidden ones are never flagged: Tableau doesn't show them either):

- ``off-page``: part of it lies outside the page (2 px of slack); S1 if less than half shows,
  else S3;
- ``zero-size``: no width or no height, S1;
- ``too-small``: smaller than its type needs to show anything (a table its header and a few rows,
  sized by the rows it has when known; a card its value; a chart its marks), S2;
- ``overlap '<other>'``: another visual, drawn over it, covers more than a tenth of it, and more
  than it did in the first pass (Tableau's own arrangement: floating zones overlap on purpose), S3.

Keys: ``"<page>::layout: visual '<sheet or name>' <check>"`` (the sheet a visual was made from,
else its name: both stay the same from round to round).
"""

from __future__ import annotations

from dataclasses import dataclass

from t2pbi.fidelity.data import count_key
from t2pbi.fidelity.project import Page, Project, Visual
from t2pbi.refine.problems import LAYOUT_CHECK, LAYOUT_LEFT_CHECK

Box = tuple[float, float, float, float]  # x, y, width, height, in the page's units

# Slack before a visual counts as off the page, in page units.
_SLACK = 2.0
# Share of a visual another may cover before it counts as an overlap, and the growth over the
# first pass's overlap that counts as new.
_OVERLAP = 0.10
_OVERLAP_GROWTH = 0.05
# A table or matrix: its header, then rows of this height (Power BI's default text), at least
# this many (fewer when it has fewer).
_TABLE_HEADER = 32.0
_TABLE_ROW = 22.0
_TABLE_ROWS = 3
# The smallest (width, height) a visual of each kind shows anything in.
_CARD = (60.0, 40.0)
_SLICER = (60.0, 45.0)
_CHART = (80.0, 60.0)
_TABLES = ("tableEx", "pivotTable")
_CARDS = ("card", "cardVisual", "multiRowCard", "kpi")
# Visuals that show no data of their own: no minimum size.
_DECOR = ("textbox", "shape", "image", "actionButton", "basicShape")


@dataclass(frozen=True)
class LayoutFailure:
    page: str
    visual: str  # the visual's name (its folder)
    label: str  # the sheet it was made from, else its name: the visual's part of the key
    check: str  # "off-page", "zero-size", "too-small", "overlap '<other>'"
    severity: int
    detail: str

    @property
    def key(self) -> str:
        return layout_key(self.page, self.label, self.check)


def visual_label(visual: Visual) -> str:
    """How a key names a visual: the Tableau sheet it was made from, else its name."""

    return visual.sheet or visual.name


def layout_key(page: str, label: str, check: str) -> str:
    return f"{page}::{LAYOUT_CHECK}visual '{label}' {check}"


def left_key(page: str, label: str) -> str:
    """The key of what the layout agent left on a visual (t2pbi.refine.layout_agent): one per
    visual, its aspect in the note, so it keeps its key whatever word the agent uses for it."""

    return f"{page}::{LAYOUT_LEFT_CHECK}visual '{label}'"


def describe(visual: Visual) -> str:
    """A visual as a sentence names it: its type, and its title or text or sheet."""

    name = visual.title or (visual.text or "").split("\n", 1)[0][:40] or visual.sheet or visual.name
    return f"{visual.visual_type} '{name}'"


def minimum_size(visual: Visual, rows: int | None = None) -> tuple[float, float] | None:
    """The smallest (width, height) ``visual`` shows anything in; None for visuals with no data
    of their own (a textbox: the look judges its text). ``rows``: the groups it shows, when known."""

    kind = visual.visual_type
    if kind in _DECOR or not kind:
        return None
    if kind in _TABLES:
        shown = _TABLE_ROWS if rows is None else max(1, min(_TABLE_ROWS, rows))
        return (_CHART[0], _TABLE_HEADER + shown * _TABLE_ROW)
    if kind in _CARDS:
        return _CARD
    if kind == "slicer":
        return _SLICER
    return _CHART


def check_page(page: Page, counts: dict[str, int] | None = None, reference: dict[str, Box] | None = None) -> list[LayoutFailure]:
    """The layout checks of one page (the module docstring). ``counts``: the visuals' group counts
    (t2pbi.fidelity.data.count_key); ``reference``: each visual's box in the first pass, by the same
    key (its Tableau zone)."""

    counts, reference = counts or {}, reference or {}
    shown = [v for v in page.visuals if not v.hidden and v.position is not None]
    failures: list[LayoutFailure] = []

    def fail(visual: Visual, check: str, severity: int, detail: str) -> None:
        failures.append(LayoutFailure(page.display_name, visual.name, visual_label(visual), check, severity, detail))

    for visual in shown:
        x, y, w, h = visual.position  # type: ignore[misc]
        what = describe(visual)
        if w < 1 or h < 1:
            fail(visual, "zero-size", 1, f"{what} is shown with no {'width' if w < 1 else 'height'} ({w:.0f} x {h:.0f}).")
            continue
        if page.width and page.height and (x < -_SLACK or y < -_SLACK or x + w > page.width + _SLACK
                                            or y + h > page.height + _SLACK):
            inside = _area(_intersection((x, y, w, h), (0, 0, page.width, page.height))) / (w * h)
            fail(visual, "off-page", 1 if inside < 0.5 else 3,
                 f"{what} at ({x:.0f}, {y:.0f}), {w:.0f} x {h:.0f}, lies {1 - inside:.0%} outside the "
                 f"{page.width:.0f} x {page.height:.0f} page.")
        rows = counts.get(count_key(page.display_name, visual.name))
        least = minimum_size(visual, rows)
        if least and (w < least[0] - 0.5 or h < least[1] - 0.5):
            needs = f" (its {rows} row(s))" if rows is not None and visual.visual_type in _TABLES else ""
            fail(visual, "too-small", 2,
                 f"{what} is {w:.0f} x {h:.0f}: too small to show anything; a {visual.visual_type} needs at "
                 f"least {least[0]:.0f} x {least[1]:.0f}{needs}.")

    for lower in shown:
        for upper in shown:
            if upper is lower or (upper.z, upper.name) <= (lower.z, lower.name):
                continue
            share = _covered(lower.position, upper.position)  # type: ignore[arg-type]
            if share <= _OVERLAP:
                continue
            key_low, key_up = count_key(page.display_name, lower.name), count_key(page.display_name, upper.name)
            before = (_covered(reference[key_low], reference[key_up])
                      if key_low in reference and key_up in reference else 0.0)
            if share <= before + _OVERLAP_GROWTH:
                continue
            fail(lower, f"overlap '{visual_label(upper)}'", 3,
                 f"{describe(upper)}, drawn over {describe(lower)}, covers {share:.0%} of it"
                 + (f" ({before:.0%} in Tableau's arrangement)." if before else "."))
    return failures


def check_project(project: Project, counts: dict[str, int] | None = None,
                  reference: dict[str, Box] | None = None) -> dict[str, tuple[int, str]]:
    """Every page's layout failures: key -> (severity, detail)."""

    return {f.key: (f.severity, f.detail) for page in project.pages for f in check_page(page, counts, reference)}


def reference_boxes(project: Project) -> dict[str, Box]:
    """Each visual's box as the first pass placed it, by :func:`count_key`: its Tableau zone,
    scaled to the page (the overlap check's baseline, and the layout agent's guide)."""

    return {count_key(page.display_name, v.name): v.position for page in project.pages for v in page.visuals
            if v.position is not None}


def _intersection(a: Box, b: Box) -> Box:
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    return (x1, y1, max(0.0, x2 - x1), max(0.0, y2 - y1))


def _area(box: Box) -> float:
    return max(0.0, box[2]) * max(0.0, box[3])


def _covered(lower: Box, upper: Box) -> float:
    """The share of ``lower`` that ``upper`` covers."""

    area = _area(lower)
    return _area(_intersection(lower, upper)) / area if area else 0.0
