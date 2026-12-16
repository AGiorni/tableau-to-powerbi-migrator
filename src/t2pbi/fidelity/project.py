"""Read an emitted Power BI project back from disk: report pages and visuals (PBIR) and measures (TMDL).

Fidelity is judged on the files the user receives, not on t2pbi's in-memory IR, so a bug in the
writers counts against the score.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

_MEASURE_LINE = re.compile(r"^\tmeasure (?:'((?:[^']|'')+)'|(\S+)) =(.*)$")
# A column line, or a calculated column's (``column 'Age group' = SWITCH(...)``).
_COLUMN_LINE = re.compile(r"^\tcolumn (?:'((?:[^']|'')+)'|([^\s=]+))\s*(?:=.*)?$")
_TABLE_LINE = re.compile(r"^table (?:'((?:[^']|'')+)'|(\S+))\s*$")
# The string a DAX expression starts with, also as CONCATENATE's first argument.
_LEADING_TEXT = re.compile(r'^\s*(?:CONCATENATE\s*\(\s*)?"((?:[^"]|"")*)"', re.IGNORECASE)


@dataclass
class Visual:
    name: str
    visual_type: str
    title: str | None
    # Role -> the field expression of each projection (the PBIR "field" object).
    roles: dict[str, list[dict]] = field(default_factory=dict)
    # The visual's sort, in order: (field expression, "Ascending" | "Descending").
    sort: list[tuple[dict, str]] = field(default_factory=list)
    # The report-page tooltip shown on hover: that page's name (from visualTooltip's section).
    tooltip_page: str | None = None
    # The Tableau sheet it was made from (t2pbi's "t2pbi.sheet" annotation), when recorded.
    sheet: str | None = None
    # Where it sits on its page, in the page's own units: (x, y, width, height).
    position: tuple[float, float, float, float] | None = None
    # A textbox's text, its paragraphs joined by newlines.
    text: str | None = None
    # On the page but not drawn ("isHidden"): a zone the Tableau author hid, a sheet swapped out.
    hidden: bool = False
    # Its place in the page's stacking order: a higher z is drawn over a lower one.
    z: int = 0
    # The measure its title comes from, when it has one (a title that follows the selection); its
    # ``title`` is then the text the measure starts with (read_project), None when it starts
    # with something else.
    title_measure: str | None = None


@dataclass
class Page:
    name: str
    display_name: str
    page_type: str | None
    visibility: str | None
    visuals: list[Visual] = field(default_factory=list)
    # The page's size and how Desktop fits it in its canvas ("FitToPage", "ActualSize", ...).
    width: float | None = None
    height: float | None = None
    display_option: str | None = None


@dataclass
class Project:
    pages: list[Page]
    # Measure name -> (table, DAX expression), from the TMDL table files.
    measures: dict[str, tuple[str, str]]
    # Table -> its column names, from the TMDL table files.
    columns: dict[str, list[str]] = field(default_factory=dict)

    def page(self, display_name: str) -> Page | None:
        return next((p for p in self.pages if p.display_name == display_name), None)


def read_project(project_dir: str | Path) -> Project:
    """Read the ``*.Report`` and ``*.SemanticModel`` folders under ``project_dir``."""

    root = Path(project_dir)
    report = next(root.glob("*.Report"), None)
    model = next(root.glob("*.SemanticModel"), None)
    tables = model / "definition" / "tables" if model else None
    pages = _read_pages(report / "definition" / "pages") if report else []
    measures = _read_measures(tables) if tables else {}
    for visual in (v for page in pages for v in page.visuals if v.title_measure):
        dax = measures.get(visual.title_measure, ("", ""))[1]
        visual.title = static_text(dax)
    return Project(pages=pages, measures=measures, columns=_read_columns(tables) if tables else {})


def _table_name(tmdl: Path, lines: list[str]) -> str:
    """The table a .tmdl file declares (``table 'Sales | 2024'``): the file name needn't be it,
    since names with characters Windows forbids are written under a cleaned file name."""

    for line in lines:
        match = _TABLE_LINE.match(line)
        if match:
            return (match.group(1) or "").replace("''", "'") or match.group(2)
    return tmdl.stem


def _read_columns(tables_dir: Path) -> dict[str, list[str]]:
    columns: dict[str, list[str]] = {}
    for tmdl in sorted(tables_dir.glob("*.tmdl")):
        names = []
        lines = tmdl.read_text(encoding="utf-8").splitlines()
        for line in lines:
            match = _COLUMN_LINE.match(line)
            if match:
                names.append((match.group(1) or "").replace("''", "'") or match.group(2))
        columns[_table_name(tmdl, lines)] = names
    return columns


def _read_pages(pages_dir: Path) -> list[Page]:
    order = []
    pages_json = pages_dir / "pages.json"
    if pages_json.is_file():
        order = json.loads(pages_json.read_text(encoding="utf-8")).get("pageOrder", [])
    pages = []
    for page_json in pages_dir.glob("*/page.json"):
        raw = json.loads(page_json.read_text(encoding="utf-8"))
        visuals = [_read_visual(v) for v in sorted(page_json.parent.glob("visuals/*/visual.json"))]
        pages.append(
            Page(
                name=raw["name"],
                display_name=raw.get("displayName", raw["name"]),
                page_type=raw.get("type"),
                visibility=raw.get("visibility"),
                visuals=visuals,
                width=raw.get("width"),
                height=raw.get("height"),
                display_option=raw.get("displayOption"),
            )
        )
    pages.sort(key=lambda p: order.index(p.name) if p.name in order else len(order))
    return pages


def _read_visual(path: Path) -> Visual:
    raw = json.loads(path.read_text(encoding="utf-8"))
    body = raw.get("visual", {})
    query = body.get("query", {})
    roles = {
        role: [p["field"] for p in state.get("projections", [])]
        for role, state in query.get("queryState", {}).items()
    }
    sort = [
        (s["field"], s.get("direction", "Ascending"))
        for s in query.get("sortDefinition", {}).get("sort", [])
        if "field" in s
    ]
    title, title_measure = title_expression(body)
    return Visual(
        name=raw.get("name", path.parent.name),
        visual_type=body.get("visualType", ""),
        title=title,
        title_measure=title_measure,
        roles=roles,
        sort=sort,
        tooltip_page=_tooltip_page(body),
        sheet=sheet_annotation(raw),
        position=_position(raw),
        text=_textbox_text(body),
        hidden=raw.get("isHidden") is True,
        z=_z(raw),
    )


def _z(raw: dict) -> int:
    position = raw.get("position")
    value = position.get("z") if isinstance(position, dict) else None
    return int(value) if isinstance(value, (int, float)) else 0


def _position(raw: dict) -> tuple[float, float, float, float] | None:
    position = raw.get("position")
    if not isinstance(position, dict):
        return None
    try:
        return tuple(float(position.get(k, 0)) for k in ("x", "y", "width", "height"))  # type: ignore[return-value]
    except (TypeError, ValueError):
        return None


def _textbox_text(body: dict) -> str | None:
    """A textbox's text (``objects.general.paragraphs``), its paragraphs on lines of their own."""

    try:
        paragraphs = body["objects"]["general"][0]["properties"]["paragraphs"]
    except (KeyError, IndexError, TypeError):
        return None
    if not isinstance(paragraphs, list):
        return None
    lines = ["".join(str(run.get("value", "")) for run in p.get("textRuns", []) if isinstance(run, dict))
             for p in paragraphs if isinstance(p, dict)]
    return "\n".join(lines).strip() or None


def sheet_annotation(raw: dict) -> str | None:
    """The Tableau sheet a visual.json says it was made from (the ``t2pbi.sheet`` annotation)."""

    for note in raw.get("annotations") or []:
        if isinstance(note, dict) and note.get("name") == "t2pbi.sheet":
            return note.get("value")
    return None


def _tooltip_page(body: dict) -> str | None:
    try:
        value = body["visualContainerObjects"]["visualTooltip"][0]["properties"]["section"]["expr"]["Literal"]["Value"]
    except (KeyError, IndexError, TypeError):
        return None
    return value[1:-1] if len(value) >= 2 and value[0] == value[-1] == "'" else value


def title_expression(body: dict) -> tuple[str | None, str | None]:
    """A visual's title: its text when it is a literal (``'Sales by Category'``), or the measure it
    comes from (a title that follows the selection: ``"Sales by Category " & [Selected State]``).
    (None, None) when it has neither."""

    try:
        expr = body["visualContainerObjects"]["title"][0]["properties"]["text"]["expr"]
    except (KeyError, IndexError, TypeError):
        return None, None
    literal = expr.get("Literal") if isinstance(expr, dict) else None
    if isinstance(literal, dict) and isinstance(literal.get("Value"), str):
        value = literal["Value"]
        if len(value) >= 2 and value[0] == value[-1] == "'":
            return value[1:-1].replace("''", "'"), None
        return value, None
    measure = expr.get("Measure") if isinstance(expr, dict) else None
    if isinstance(measure, dict) and isinstance(measure.get("Property"), str):
        return None, measure["Property"]
    return None, None


def static_text(dax: str) -> str | None:
    """The text a DAX expression starts with (``"Sales by Category " & [Selected State]`` ->
    ``Sales by Category``); None when it starts with something else, whose text only the drawn
    page shows."""

    match = _LEADING_TEXT.match(dax)
    return (match.group(1).replace('""', '"').strip() or None) if match else None


def _read_measures(tables_dir: Path) -> dict[str, tuple[str, str]]:
    measures: dict[str, tuple[str, str]] = {}
    for tmdl in sorted(tables_dir.glob("*.tmdl")):
        lines = tmdl.read_text(encoding="utf-8").splitlines()
        table = _table_name(tmdl, lines)
        for i, line in enumerate(lines):
            match = _MEASURE_LINE.match(line)
            if not match:
                continue
            name = (match.group(1) or "").replace("''", "'") or match.group(2)
            expression = match.group(3).strip()
            if not expression:  # multi-line expression: the more-indented lines that follow
                body = []
                for following in lines[i + 1 :]:
                    if following.startswith("\t\t\t"):
                        body.append(following.strip())
                    elif following.strip():
                        break
                expression = " ".join(body)
            measures[name] = (table, expression)
    return measures
