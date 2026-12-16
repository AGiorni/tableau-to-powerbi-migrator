"""The visual judge: does each element of a migrated page do the job it does in Tableau?

Per page, one model call with what answers that question: the user's screenshots of the Tableau
original and its facts from the workbook (refine.facts), the Power BI page as Desktop draws it and
as its files describe it, what the exact checks already found on it, and what the judge itself
found there before. The judge states what the page is for (its analytical intent), reviews every
element, and reports each difference as a finding: an element, an aspect, a severity on the
first-pass scale (S1–S4, the owner's decision), and a note (DEVLOG 2026-12-08).

Findings are followed round to round by key (refine.problems.reconcile), so the judge never writes
a key itself:

- the elements are a closed list built here from the Tableau workbook (:func:`inventory`), which
  never changes: ``sheet '<name>'``, ``filter '<field>'``, ``text '<first words>'``, or ``page``.
  On a worksheet's page the only element is ``page``, so a difference can't move between two;
- the aspects are a closed list (:data:`ASPECTS`), first one that applies;
- its earlier findings on the page come back to it numbered (E1, E2, ...), to confirm or clear one
  by one; an answer is matched by that reference, by the key, or by the key echoed with the rest of
  its line. One still there keeps its key and the more severe of its two ratings (the owner's
  decision), so a problem the agent made worse shows; one it doesn't answer is carried over, not
  resolved.

Code builds the key (problems.judge_key). A finding an exact check already measures is dropped
(:func:`drop_covered`): it would be counted twice.

Layout is the layout stage's (DEVLOG 2026-12-09): the judge is told which visuals are shown and
have data, and what the layout checks find; "missing" means no counterpart or no data. A
"missing" finding on a visual that is shown and has data is relabelled "readability" by code
(:func:`relabel_missing`: the first HR runs called tables too short to show a row missing, S1),
and readability is dropped as covered where the layout stage looked at the page this time or a
layout check measures the visual.

The judge is independent of the refinement agent (the owner's decision): it sees the project the
agent left, never its conversation. It never gets the graph state; the node passes plain values.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from t2pbi.fidelity.derived import field_spec
from t2pbi.fidelity.project import Page, Visual
from t2pbi.fidelity.structural import matches
from t2pbi.fidelity.visual import image_block
from t2pbi.ir.tableau_ir import TableauWorkbook, strip_brackets
from t2pbi.llm import message_text, provider_error_message
from t2pbi.refine.facts import zone_ids, zone_text
from t2pbi.refine.problems import LAYOUT_CHECK, LAYOUT_LEFT_CHECK, judge_key

# What a difference is about. When one fits several, the judge takes the first that applies.
ASPECTS = ("missing", "chart_type", "fields", "date_level", "values", "colour", "sort", "filters",
           "axis", "labels", "title", "layout", "readability", "extra")
PAGE = "page"
# Pages judged at once: large multimodal calls on one deployment; more would risk its rate limit,
# and two calls in a row with no answer stop the run (llm.breaker).
JUDGE_WORKERS = 2

SYSTEM_PROMPT = """\
You review a report page that was migrated automatically from Tableau to Power BI. You get the
Tableau original (the user's screenshots and its facts from the workbook) and the migrated page
(Power BI Desktop's picture of it and its facts from the report files). Decide whether the Power BI
page does what the Tableau page does, element by element.

How to work:
1. Intent. Say what the Tableau page is for: the question it answers for its reader, what they
   compare, follow or look up. Judge everything below against that intent.
2. Elements. Go through every element of the Tableau page, by the ids you are given (a sheet, a
   filter card, a text object; "page" for the page as a whole). For each, say what it is for in
   that intent, and whether its Power BI counterpart does that job. Look at the Power BI picture
   as a whole too: anything there that Tableau doesn't show, and anything that hurts reading
   (overlapping or cut-off visuals, text too small or too large, a chart squeezed too small).
   You are told which visuals are shown and which have data: a visual that is shown and has data
   but can't be read (too small to show its rows, cut, covered) is there, so it isn't "missing":
   report it as readability.
3. Earlier findings. If you are given your earlier findings on this page, check each against the
   page as it is now, by its reference (E1, E2, ...): still there, or gone. Say gone only when the
   picture and the facts show it is fixed.
4. Findings. Report every other difference that matters, one per element and aspect. Be
   specific: what Tableau shows, what Power BI shows. Don't report what is already on the problem
   list from the exact checks: those are measured already.

Aspects (if a difference fits several, use the first that applies):
- missing: the element has no counterpart (none found, or its visual is hidden), or its data is
  empty (the data facts say so)
- chart_type: a different kind of chart, orientation or stacking
- fields: different dimensions or measures on the axes, rows, columns, colour split or table columns
- date_level: dates at a different level (by day instead of by month)
- values: the numbers or the shape of the data differ (totals, labels, KPI values, a curve's shape)
- colour: a different colour encoding, palette or legend
- sort: a different order
- filters: a filter or slicer missing, extra, or set differently
- axis: axis titles, ranges or scale that change the reading
- labels: data labels or number formats
- title: a different title
- layout: elements placed or sized so the page reads differently
- readability: overlapping, cut-off, unreadably small or oversized text or marks
- extra: something on the Power BI page that Tableau doesn't show (element "page")

Severity, on this scale (0 is reserved: the project doesn't open):
- 1 missing or empty: the element, or what it must show, isn't there, or shows no data.
- 2 means something else: a reader would draw another conclusion (a different chart type,
  fields, date level, values or colour meaning).
- 3 behaves or slices differently: sort, filters and slicers, interactions, a layout that
  changes how the page reads.
- 4 looks different: titles, shades, fonts, label formats, legend placement, minor readability.
Rate by the element's purpose: a difference that defeats what the element is for is at least 2;
one that only looks different is 4.

Ignore: Tableau's own interface around the view (its Columns, Rows, Marks and Filters panes,
toolbars, sheet tabs); Power BI Desktop's Filters pane at the right of its picture and the grey
canvas around the page; fonts and exact shades unless they hurt reading; small differences in
totals that filters explain; a map's background (its tiles come from an online map service, not
from the migration, and are grey when they don't load); visuals you are told were still loading.
Facts from the files and from querying the data are certain: trust them over the picture.

Return ONLY JSON, no prose, no code fences:
{"intent": "<one or two sentences>",
 "elements": [{"element": "<id>", "purpose": "<what it is for>", "doing_its_job": true, "note": "<why, or why not>"}],
 "previous": [{"ref": "E1", "still": true, "severity": 2, "note": "<what you see now>"}],
 "findings": [{"element": "<id>", "aspect": "<aspect>", "severity": 2, "note": "<Tableau shows ..., Power BI shows ...>"}],
 "score": <0-10: how well the Power BI page serves the Tableau page's intent>,
 "summary": "<one sentence>"}
"previous" answers every earlier finding you were given, and nothing else (empty if none).
"findings" holds only differences not listed already.
"""


# --------------------------------------------------------------------------------------------
# The page's elements
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Element:
    id: str  # "sheet '<name>'", "filter '<field>'", "text '<first words>'", or "page"
    what: str  # what it is in Tableau
    visual: Visual | None  # the Power BI visual that stands for it, when one was found


@dataclass
class Inventory:
    kind: str  # "dashboard", "worksheet" or "tooltip"
    elements: list[Element]
    extras: list[Visual]  # Power BI visuals no Tableau element accounts for

    @property
    def ids(self) -> list[str]:
        return [e.id for e in self.elements]


def inventory(workbook: TableauWorkbook, page: Page | None, name: str) -> Inventory:
    """The elements of the Tableau page ``name``, each with the Power BI visual that stands for it
    on ``page``: a dashboard's visible sheets, filter cards and text objects; a worksheet is one
    element, ``page``. Visuals are matched as the checks match them: a sheet's by its
    ``t2pbi.sheet`` annotation (by title in a project without annotations), a filter card's by the
    slicer on its field, a text object's by its text."""

    visuals = list(page.visuals) if page else []
    dash = next((d for d in workbook.dashboards if d.name == name), None)
    if dash is None:
        kind = "tooltip" if any(name in ws.tooltip_sheets for ws in workbook.worksheets) else "worksheet"
        main = next((v for v in visuals if not v.visual_type.endswith("licer")), None)
        return Inventory(kind, [Element(PAGE, f"the {kind} '{name}'", main)],
                         [v for v in visuals if main is None or v.name != main.name])

    calcs = {strip_brackets(c.name): c for ds in workbook.datasources for c in ds.calculated_fields}
    names = workbook.display_names()
    sheets = {ws.name: ws for ws in workbook.worksheets}
    annotated = any(v.sheet for v in visuals)
    used: set[str] = set()
    elements = []
    for element, zone in zone_ids(workbook, dash):
        free = [v for v in visuals if v.name not in used]
        if zone.kind == "worksheet":
            ws = sheets.get(zone.worksheet or "")
            visual = _sheet_visual(zone.worksheet or "", ws.title if ws else None, free, annotated)
            what = f"the sheet '{zone.worksheet}'" + (f" ({ws.mark_class} marks)" if ws else "")
        elif zone.kind == "filter":
            spec = field_spec(zone.field, calcs, names) if zone.field is not None else None
            visual = next((v for v in free if v.visual_type.endswith("licer") and _slicer_on(spec, v)), None)
            what = f"a filter card on {spec}"
        else:
            text = zone_text(zone)
            visual = next((v for v in free if v.visual_type == "textbox" and _same_text(v.text, text)), None)
            what = f"a text object: {text[:160]!r}"
        if visual is not None:
            used.add(visual.name)
        elements.append(Element(element, what, visual))
    return Inventory("dashboard", elements, [v for v in visuals if v.name not in used])


def _sheet_visual(sheet: str, title: str | None, visuals: list[Visual], annotated: bool) -> Visual | None:
    if annotated:
        return next((v for v in visuals if v.sheet == sheet), None)
    return next((v for v in visuals if v.title == sheet or (title and v.title and v.title.startswith(title))), None)


def _slicer_on(spec, visual: Visual) -> bool:
    if spec is None:
        return False
    try:
        return any(matches(spec, f, None) for f in visual.roles.get("Values", []))
    except Exception:  # noqa: BLE001 - a field the matcher can't place isn't this filter's
        return False


def _same_text(shown: str | None, text: str) -> bool:
    a, b = " ".join((shown or "").split()), " ".join(text.split())
    return bool(a and b) and (a == b or a.startswith(b[:40]) or b.startswith(a[:40]))


def describe_visual(visual: Visual) -> str:
    title = f", '{visual.title}'" if visual.title else ""
    if visual.title_measure:  # a title that follows the selection
        title = f", '{visual.title} …'" if visual.title else ", a title"
        title += f" from the measure '{visual.title_measure}'"
    return f"visual {visual.name} ({visual.visual_type}{title})"


# --------------------------------------------------------------------------------------------
# One page's judgement
# --------------------------------------------------------------------------------------------


@dataclass
class JudgeInputs:
    """Everything the judge is told about one page, as plain values."""

    page: str  # display name
    page_id: str
    tableau_images: list[Path]
    tableau: dict  # refine.facts.tableau_facts
    inventory: Inventory
    powerbi_image: Path
    powerbi: dict  # ReportFiles.overview
    data_facts: list[str] = field(default_factory=list)
    loading: list[str] = field(default_factory=list)
    # The exact checks failing on the page now: key -> detail.
    known: dict[str, str] = field(default_factory=dict)
    # The judge's open findings on the page: key -> (severity, note).
    previous: dict[str, tuple[int, str]] = field(default_factory=dict)
    # What the judge said the page is for, last time.
    intent: str = ""
    # The groups each visual shows (visual name -> count; about a table's rows), when known.
    counts: dict[str, int] = field(default_factory=dict)
    # The layout checks failing on the page now: key -> detail.
    layout: dict[str, str] = field(default_factory=dict)
    # The layout stage looked at this page for this assessment: readability is its.
    layout_owned: bool = False


@dataclass
class PageJudgement:
    score: int | None = None  # None: not judged (error says why)
    intent: str = ""
    summary: str = ""
    # What is wrong now: new findings and earlier ones still there, key -> (severity, note).
    found: dict[str, tuple[int, str]] = field(default_factory=dict)
    # Earlier findings it didn't answer: carried over as they were, neither found nor resolved.
    unanswered: list[str] = field(default_factory=list)
    elements: list[dict] = field(default_factory=list)  # its review of each element, for the record
    dropped: list[str] = field(default_factory=list)  # answer items not used, and why
    error: str | None = None
    answer: dict = field(default_factory=dict)  # its answer as it gave it, for the record


def build_messages(inputs: JudgeInputs) -> list:
    """The call for one page: the fixed system prompt, then the Tableau original in a message of its
    own (the same at every look at the page), then the Power BI page with what is already known.

    Azure reads from its cache only whole messages seen before at the start of a request (DEVLOG
    2026-12-10): with the Tableau side in a message of its own, a later look at the page can read
    its images and facts from the cache instead of paying for them again."""

    from langchain_core.messages import HumanMessage, SystemMessage

    inv = inputs.inventory
    count = len(inputs.tableau_images)
    tableau: list[dict] = [_text(f'Page "{inputs.page}" ({inv.kind}). First the Tableau original, then (in the '
                                 "next message) the migrated Power BI page.")]
    for n, image in enumerate(inputs.tableau_images, 1):
        view = f" (view {n} of {count}: {image.name})" if count > 1 else ""
        tableau += [_text(f"Image {n}: the Tableau original{view}."), image_block(image)]
    tableau.append(_text(
        'The Tableau original, from its workbook (field specs: "Sales:sum" is a sum of Sales, '
        '"profit ratio:measure" a measure, "Order Date:month" a date by month):\n'
        + json.dumps(inputs.tableau, indent=1, ensure_ascii=False)
        + "\n\nIts elements, by id (use these ids):\n" + "\n".join(f"- {e.id}: {e.what}" for e in inv.elements)
    ))
    content: list[dict] = []
    if inputs.intent:
        content.append(_text(f"What you said the page is for, last time: {inputs.intent}"))
    content += [
        _text(f"Image {count + 1}: the migrated Power BI page, as Power BI Desktop draws it."),
        image_block(inputs.powerbi_image),
    ]
    text = ("The Power BI page, from its files (position: x, y, width, height on the page):\n"
            + json.dumps(inputs.powerbi, indent=1, ensure_ascii=False)
            + "\n\nThe Power BI visual standing for each element (certain, from the files and the data: "
            "whether it is shown, whether it has data, what the layout checks find):\n"
            + "\n".join(element_facts(inputs)))
    if inv.extras:
        text += "\nPower BI visuals no Tableau element accounts for:\n" + "\n".join(
            f"- {describe_visual(v)}" for v in inv.extras)
    content.append(_text(text))
    if inputs.data_facts:
        content.append(_text(
            "Facts from querying the page's data (certain; trust them over the picture: an empty visual "
            "is empty in the data, not still loading):\n" + "\n".join(f"- {f}" for f in inputs.data_facts)))
    if inputs.loading:
        content.append(_text(
            "These visuals were still loading when the page was captured (their queries hadn't finished): "
            + "; ".join(f"'{v}'" for v in inputs.loading) + ". A blank visual or a spinner there isn't a "
            "difference: judge the rest of the page."))
    if inputs.known:
        content.append(_text(
            "Already on the problem list from exact checks of the files and the data (don't report these "
            "again):\n" + "\n".join(f"- {key.split('::', 1)[-1]}: {detail}" for key, detail in inputs.known.items())))
    if inputs.previous:
        content.append(_text(
            'Your earlier findings on this page, to check one by one against the page as it is now (answer '
            'each in "previous" by its reference, E1, E2, ...):\n'
            + "\n".join(f"- {ref}: {key.split('::judge: ', 1)[-1]} (severity {inputs.previous[key][0]}): "
                        f"{inputs.previous[key][1]}" for ref, key in _refs(inputs.previous).items())))
    return [SystemMessage(content=SYSTEM_PROMPT), HumanMessage(content=tableau), HumanMessage(content=content)]


def element_facts(inputs: JudgeInputs) -> list[str]:
    """One line per element: its visual, whether it's shown, whether it has data, and the layout
    checks failing on it."""

    lines = []
    for e in inputs.inventory.elements:
        visual = e.visual
        if visual is None:
            lines.append(f"- {e.id}: none found")
            continue
        count = inputs.counts.get(visual.name)
        data = ("data not known" if count is None else f"has data ({count} group(s))" if count else "no data")
        checks = _layout_checks(inputs.layout, visual)
        lines.append(f"- {e.id}: {describe_visual(visual)}, {'hidden' if visual.hidden else 'shown'}, {data}"
                     + (f"; layout: {'; '.join(checks)}" if checks else ""))
    return lines


def _layout_checks(layout: dict[str, str], visual: Visual) -> list[str]:
    label = f"visual '{visual.sheet or visual.name}' "
    return [detail for key, detail in layout.items() if label in key.split("::", 1)[-1]]


def relabel_missing(
    found: dict[str, tuple[int, str]], page: str, inventory: Inventory, counts: dict[str, int],
) -> tuple[dict[str, tuple[int, str]], list[str]]:
    """The judge's findings with "missing" on an element whose visual is shown and has data made
    "readability" (at S2 at most: it is there, but can't be read), and a note for each. The first
    HR runs' judge called tables too short to show a row missing, S1, and the developer was sent
    looking for content that was there (DEVLOG 2026-12-09)."""

    by_id = {e.id: e for e in inventory.elements}
    prefix = f"{page}::judge: "
    kept: dict[str, tuple[int, str]] = {}
    notes: list[str] = []
    for key, (severity, note) in found.items():
        element, _, aspect = key.removeprefix(prefix).rpartition(" ")
        visual = by_id[element].visual if element in by_id else None
        count = counts.get(visual.name) if visual is not None else None
        if aspect == "missing" and visual is not None and not visual.hidden and count:
            key, severity = judge_key(page, element, "readability"), max(2, severity)
            notes.append(f"{judge_key(page, element, 'missing')}: relabelled readability: its visual {visual.name} "
                         f"is shown and has data ({count} group(s))")
        if key in kept:
            was, said = kept[key]
            severity, note = min(was, severity), "; ".join(dict.fromkeys(n for n in (said, note) if n))
        kept[key] = (severity, note)
    return kept, notes


def judge_page(chat_model: Any, inputs: JudgeInputs) -> PageJudgement:
    """Ask the judge about one page. A failed call is a page not judged, never an exception."""

    try:
        response = chat_model.invoke(build_messages(inputs))
    except Exception as exc:  # noqa: BLE001 - reported; an LLM that stops answering stops the run (llm.breaker)
        return PageJudgement(error=provider_error_message(exc))
    return parse_judgement(message_text(response), inputs.page, inputs.inventory, inputs.previous)


def judge_all(chat_model: Any, inputs: Sequence[JudgeInputs]) -> list[PageJudgement]:
    """Judge the pages, :data:`JUDGE_WORKERS` at a time, in their order. Each call runs in a copy
    of the caller's context, so the run's callbacks (the live log, the LLM breaker) see it."""

    from langchain_core.runnables.config import ContextThreadPoolExecutor

    if not inputs:
        return []
    with ContextThreadPoolExecutor(max_workers=JUDGE_WORKERS) as pool:
        return list(pool.map(lambda page: judge_page(chat_model, page), list(inputs)))


def parse_judgement(
    text: Any, page: str, inventory: Inventory, previous: dict[str, tuple[int, str]] | None = None
) -> PageJudgement:
    """Read the judge's JSON answer. Items it can't use are dropped one by one (and listed); only
    an answer with no readable JSON or no score leaves the page not judged."""

    previous = previous or {}
    raw = text if isinstance(text, str) else ""
    start, end = raw.find("{"), raw.rfind("}")
    try:
        data = json.loads(raw[start : end + 1]) if start != -1 and end > start else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return PageJudgement(error=f"unreadable judgement: {raw[:200]!r}")
    score = data.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        return PageJudgement(error=f"the judgement has no score: {raw[:200]!r}")
    judged = PageJudgement(score=max(0, min(10, int(score))), intent=_str(data.get("intent")),
                           summary=_str(data.get("summary")), elements=list(_items(data.get("elements"))),
                           answer=data)
    found: dict[str, tuple[int, str]] = {}

    def add(key: str, severity: int, note: str) -> None:
        if key in found:  # one finding per key: the more severe rating, both notes
            was, said = found[key]
            severity, note = min(was, severity), "; ".join(dict.fromkeys(n for n in (said, note) if n))
        found[key] = (severity, note)

    answered: set[str] = set()
    refs = _refs(previous)
    for item in _items(data.get("previous")):
        key = _earlier(item.get("ref") or item.get("key"), previous, refs)
        if key is None:
            judged.dropped.append(f"previous {item.get('ref') or item.get('key')!r}: not one of its earlier findings")
            continue
        if not isinstance(item.get("still"), bool):
            judged.dropped.append(f"previous {key!r}: neither still there nor gone")
            continue
        answered.add(key)
        if item["still"]:
            was, said = previous[key]
            now = _severity(item.get("severity"))
            add(key, min(was, now) if now else was, _str(item.get("note")) or said)
    ids = set(inventory.ids)
    for item in _items(data.get("findings")):
        aspect, severity, note = item.get("aspect"), _severity(item.get("severity")), _str(item.get("note"))
        if aspect not in ASPECTS or severity is None:
            judged.dropped.append(f"finding {json.dumps(item, ensure_ascii=False)[:160]}: aspect or severity not usable")
            continue
        element = item.get("element")
        if element not in ids:
            if isinstance(element, str) and element and element != PAGE:
                note = f"{element}: {note}"  # an element the inventory doesn't name: about the page
            element = PAGE
        key = judge_key(page, element, aspect)
        if key in previous:  # reported again as new: it is still there
            answered.add(key)
            severity = min(severity, previous[key][0])
        add(key, severity, note)
    judged.found = found
    judged.unanswered = [key for key in previous if key not in answered]
    return judged


# --------------------------------------------------------------------------------------------
# What the exact checks already measure
# --------------------------------------------------------------------------------------------

# Per aspect, the exact checks that measure it: a check's name, or a prefix ending in "[" or " ".
_COVERED = {
    "missing": ("page", "visual", "contains[", "slicer[", "data: "),
    "chart_type": ("visual-type",),
    "fields": ("fields[", "fields:no-extras"),
    "date_level": ("fields[",),
    "values": ("data: ",),
    "sort": ("sort",),
    "filters": ("slicer[",),
    "title": ("title",),
    "readability": (LAYOUT_CHECK, LAYOUT_LEFT_CHECK),
}


def drop_covered(
    found: dict[str, tuple[int, str]], page: str, inventory: Inventory, known: Iterable[str], layout_owned: bool = False,
) -> tuple[dict[str, tuple[int, str]], list[str]]:
    """The judge's findings without those an exact check failing on the page already measures
    (``known``: the failing checks' keys, derived checks, data facts and layout checks), and the
    dropped ones with why. Derived checks are keyed ``<page>::<check>`` on a worksheet's page and
    ``<page>::visual '<sheet>': <check>`` for a sheet on a dashboard. Readability is the layout
    stage's on a page it looked at for this assessment (``layout_owned``)."""

    checks = [key.split("::", 1)[1] for key in known if key.startswith(f"{page}::")]
    by_id = {e.id: e for e in inventory.elements}
    prefix = f"{page}::judge: "
    kept: dict[str, tuple[int, str]] = {}
    dropped: list[str] = []
    for key, value in found.items():
        element, _, aspect = key.removeprefix(prefix).rpartition(" ")
        if aspect == "readability" and layout_owned:
            dropped.append(f"{key}: the layout stage looked at the page for this assessment: readability is its")
            continue
        patterns = _COVERED.get(aspect, ())
        mine = _checks_on(element, by_id.get(element), inventory.kind, checks)
        hit = next((c for c in mine if _measures(c, patterns)), None)
        if hit is not None:
            dropped.append(f"{key}: already measured by the check '{hit}'")
        else:
            kept[key] = value
    return kept, dropped


def _checks_on(element: str, found: Element | None, kind: str, checks: list[str]) -> list[str]:
    """The exact checks about one element, named as checks (without a ``visual '<sheet>': `` prefix)."""

    if kind != "dashboard":  # the page is its one sheet
        return [c.split("': ", 1)[1] if c.startswith("visual '") and "': " in c else c for c in checks]
    if element == PAGE:
        return [c for c in checks
                if not c.startswith(("visual '", "contains[", "slicer[", "data: ", LAYOUT_CHECK, LAYOUT_LEFT_CHECK))]
    mine: list[str] = []
    if element.startswith("sheet '"):
        name = element[len("sheet '"):-1]
        mine = [c.split("': ", 1)[1] for c in checks if c.startswith(f"visual '{name}': ")]
        mine += [c for c in checks if c == f"contains[{name}]"]
        if found is not None and found.visual is not None:
            label = found.visual.title or found.visual.name
            mine += [c for c in checks if c.startswith(f"data: visual '{label}'")]
    elif element.startswith("filter '"):
        name = element[len("filter '"):-1]
        mine = [c for c in checks if c.startswith(f"slicer[{name}")]
    if found is not None and found.visual is not None:  # the layout checks on its visual
        label = f"visual '{found.visual.sheet or found.visual.name}' "
        mine += [c for c in checks if c.startswith((f"{LAYOUT_CHECK}{label}", f"{LAYOUT_LEFT_CHECK}{label}"))
                 or c == f"{LAYOUT_LEFT_CHECK}{label.rstrip()}"]  # the layout agent's: one per visual
    return mine


def _measures(check: str, patterns: Sequence[str]) -> bool:
    return any(check == p or (p[-1] in "[ " and check.startswith(p)) for p in patterns)


# --------------------------------------------------------------------------------------------
# The record
# --------------------------------------------------------------------------------------------


def write_judgement(path: Path, inputs: JudgeInputs, judged: PageJudgement, kept: dict, dropped: list[str]) -> None:
    """The whole judgement of a page, for whoever wants to see why the judge said what it said."""

    record = {
        "page": inputs.page,
        "score": judged.score,
        "intent": judged.intent,
        "summary": judged.summary,
        "elements": judged.elements,
        "findings": {key: {"severity": sev, "note": note} for key, (sev, note) in kept.items()},
        "earlier_findings_not_answered": judged.unanswered,
        "dropped": [*judged.dropped, *dropped],
        "inventory": [{"element": e.id, "what": e.what, "visual": e.visual.name if e.visual else None}
                      for e in inputs.inventory.elements],
        "extras": [describe_visual(v) for v in inputs.inventory.extras],
        "earlier_findings_given": {ref: key for ref, key in _refs(inputs.previous).items()},
        "answer": judged.answer,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _refs(previous: dict[str, tuple[int, str]]) -> dict[str, str]:
    """The references the judge answers its earlier findings by: E1, E2, ... -> key, in order."""

    return {f"E{n}": key for n, key in enumerate(previous, 1)}


def _earlier(given: Any, previous: dict[str, tuple[int, str]], refs: dict[str, str]) -> str | None:
    """Which earlier finding an answer is about: by its reference ("E2"), its key, or its key
    echoed with what followed it in the prompt. A real run's judge answered with whole lines,
    "<key> (severity 2): <note>", and an exact match dropped them all (DEVLOG 2026-12-09)."""

    if not isinstance(given, str):
        return None
    given = given.strip().lstrip("-").strip()
    ref = given.split(":", 1)[0].strip().upper()
    if ref in refs:
        return refs[ref]
    if given in previous:
        return given
    by_key = [key for key in previous if given.startswith(key)]
    by_check = [key for key in previous if given.startswith(key.split("::judge: ", 1)[-1])]
    hits = by_key or by_check
    return max(hits, key=len) if hits else None


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def _items(value: Any) -> Iterable[dict]:
    return (item for item in value if isinstance(item, dict)) if isinstance(value, list) else ()


def _str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _severity(value: Any) -> int | None:
    """A severity the judge gave, as 1–4 ("S2" and "2" read as 2); None if it isn't one."""

    if isinstance(value, str):
        value = value.strip().upper().removeprefix("S")
        value = int(value) if value.isdigit() else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return min(4, max(1, int(value)))
