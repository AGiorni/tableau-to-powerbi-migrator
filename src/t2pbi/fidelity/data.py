"""Data facts: does each visual have any data to show? Asked of the model engine, not of a picture.

A screenshot can't say *why* a visual is empty (still drawing? a blank measure? no rows?), and the
visual judge would only guess. The engine can: for every visual, one DAX query asks, for each value
it shows, how many of the visual's groups (the combinations of its column fields) have a non-blank
value. Zero means the visual shows nothing for that value, whatever the picture looks like. A value
that is a placeholder measure (``BLANK()``, a Tableau calculation left untranslated) says so.

Visual and page filters aren't applied, so a visual emptied only by its filters isn't caught. A
visual whose query fails is skipped, not reported: broken field references are the validators' job
(``validate.report_refs``). Needs Desktop with data loaded (:mod:`t2pbi.desktop.session`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

from t2pbi.fidelity.numeric import DAX_AGGREGATIONS, dax_for
from t2pbi.fidelity.project import Project, Visual

# A data fact's check starts with this, after the page: "<page>::data: visual '<v>' ...".
DATA_CHECK = "data: "

Query = Callable[[str], Awaitable[list[dict[str, str]]]]


@dataclass(frozen=True)
class DataFact:
    page: str  # page display name
    visual: str  # the visual's title, else its name
    check: str  # stable id, e.g. "data: visual 'Sales by Category' value[profit ratio]"
    detail: str

    @property
    def key(self) -> str:
        """The key the review compares: ``"<page>::<check>"``."""

        return f"{self.page}::{self.check}"


@dataclass(frozen=True)
class VisualQuery:
    dax: str
    groups: list[str]  # column names the values are grouped by
    values: list[tuple[str, str]]  # (label, DAX expression) per value; empty: the rows are checked


def visual_query(visual: Visual) -> VisualQuery | None:
    """The DAX query that counts a visual's non-blank groups per value; None if it binds no field."""

    columns: dict[str, str] = {}
    values: list[tuple[str, str]] = []
    for fields in visual.roles.values():
        for expr in fields:
            if "Column" in expr:
                node = expr["Column"]
                columns.setdefault(_column(node), node.get("Property", ""))
                continue
            dax = dax_for(expr)
            if dax and all(dax != d for _, d in values):
                values.append((_label(expr), dax))
    if not columns and not values:
        return None
    group = ", ".join(columns)
    if values:
        parts = [
            f'"v{i}", COUNTROWS(SUMMARIZECOLUMNS({group + ", " if group else ""}"x", {dax}))'
            for i, (_, dax) in enumerate(values)
        ]
    else:
        parts = [f'"v0", COUNTROWS(SUMMARIZECOLUMNS({group}))']
    return VisualQuery(dax=f"EVALUATE ROW({', '.join(parts)})", groups=list(columns.values()), values=values)


@dataclass(frozen=True)
class VisualData:
    """What the engine says about the visuals' data: the facts (what has none), and per visual
    (:func:`count_key`) how many groups it shows (its most for any value, or its rows): about the
    rows a table draws, the points of a chart."""

    facts: list[DataFact]
    counts: dict[str, int]


def count_key(page: str, visual: str) -> str:
    """A visual's key in :attr:`VisualData.counts`: its page's display name and its own name."""

    return f"{page}::{visual}"


async def data_facts(project: Project, query: Query, pages: Iterable[str] | None = None) -> list[DataFact]:
    """A fact for every value (or visual without values) that has no data; ``pages`` limits the
    check to those page display names."""

    return (await visual_data(project, query, pages)).facts


async def visual_data(project: Project, query: Query, pages: Iterable[str] | None = None) -> VisualData:
    """The data facts and the visuals' group counts (:class:`VisualData`), one query per visual;
    ``pages`` limits them to those page display names."""

    wanted = set(pages) if pages is not None else None
    facts: list[DataFact] = []
    counts: dict[str, int] = {}
    for page in project.pages:
        if wanted is not None and page.display_name not in wanted:
            continue
        for visual in page.visuals:
            planned = visual_query(visual)
            if planned is None:
                continue
            try:
                rows = await query(planned.dax)
            except Exception:  # noqa: BLE001, S112 - an unqueryable visual is the validators' finding
                continue
            row = rows[0] if rows else {}
            name = visual.title or visual.name
            per = f"for every {', '.join(planned.groups)}" if planned.groups else "in total"
            found = [_count(row.get(f"v{i}")) for i in range(max(1, len(planned.values)))]
            counts[count_key(page.display_name, visual.name)] = max(found)
            if not planned.values:
                if found[0] == 0:
                    facts.append(DataFact(page.display_name, name, f"{DATA_CHECK}visual '{name}' rows",
                                          f"Visual '{name}' has no rows to show."))
                continue
            for (label, _), count in zip(planned.values, found, strict=True):
                if count == 0:
                    detail = f"Visual '{name}' shows no data for {label}: it is blank {per}"
                    if _is_placeholder(project, label):
                        detail += ". The measure is a placeholder (BLANK()) for a Tableau calculation that wasn't translated"
                    facts.append(DataFact(page.display_name, name, f"{DATA_CHECK}visual '{name}' value[{label}]",
                                          detail + "."))
    return VisualData(facts, counts)


def _column(node: dict) -> str:
    entity = node.get("Expression", {}).get("SourceRef", {}).get("Entity", "")
    return "'" + entity.replace("'", "''") + "'[" + node.get("Property", "").replace("]", "]]") + "]"


def _label(expr: dict) -> str:
    if "Measure" in expr:
        return expr["Measure"].get("Property", "")
    agg = expr.get("Aggregation", {})
    column = agg.get("Expression", {}).get("Column", {}).get("Property", "")
    return f"{DAX_AGGREGATIONS.get(agg.get('Function'), 'AGG')}({column})"


def _count(value: str | None) -> int:
    try:
        return int(float(value)) if value not in (None, "") else 0
    except ValueError:
        return 0


def _is_placeholder(project: Project, measure: str) -> bool:
    found = project.measures.get(measure)
    return found is not None and found[1].replace(" ", "").upper() == "BLANK()"
