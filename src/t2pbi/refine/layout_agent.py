"""The layout agent: one conversation per page, so that every visible visual can be read, in
Tableau's arrangement (DEVLOG 2026-12-09, a layout stage).

The first HR attrition runs showed content present but unreadable (tables too short to show a row,
values ellipsized, slicers showing only their heading), and the judge calling it missing. Layout is
a job of its own: the layout checks (t2pbi.refine.layout) are its compass, and a look at the page
as Desktop draws it (t2pbi.desktop.look) its eyes, for what only the drawn page shows.

It may change where a visual sits and how big it is, its stacking, and its formatting (fonts,
titles' and labels' sizes, word wrap); never its type, its fields, its text or what it's named,
nor what is hidden (Tableau doesn't show it either). What it can't fix that way it leaves on the
problem list with :func:`leave` (``needs-other-type`` when only a type that fits would do: the
developer agent's job), keyed by code so a problem keeps its key from round to round.

A look's pictures come in a message after the tool's answer (a tool's answer carries text only),
added once by a middleware: later calls carry them in the conversation, as its cached beginning.
"""

from __future__ import annotations

import base64
import copy
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from t2pbi.desktop.bridge import BridgeError
from t2pbi.desktop.look import Look
from t2pbi.fidelity.project import title_expression
from t2pbi.observe.usage import Usage
from t2pbi.refine.agent import AgentRun, guard, lookup, run_agent, saved_text, strict_tool
from t2pbi.refine.layout import LayoutFailure, left_key
from t2pbi.refine.report_files import ReportFileError, ReportFiles

# What the layout agent may leave for later, and how a problem it leaves is named.
ASPECTS = ("too-small", "clipped", "overlap", "unreadable-text", "needs-other-type")
# Crops in one look at most: a look is pictures in the conversation.
MAX_CROPS = 6

SYSTEM_PROMPT = """\
You fix the layout of one page of a Power BI report migrated automatically from Tableau, so that
every visible visual can be read, in Tableau's arrangement. You get the Tableau original (its
screenshots, and each element's place on the dashboard), the page's visuals with where each sits
now, where Tableau had it, how much data it has, the layout checks failing, and a look at the page
as Power BI Desktop draws it: the whole page, and close-ups of visuals.

The goal is Tableau's arrangement with every visible visual readable: not a new design, and not
"good use of space". A bigger page adds no room on screen (Desktop scales the page to the
window): room comes from the visuals' relative sizes and from smaller text. A visual is readable
when what it shows can be read: a table its header and rows (or all of them, when it has few), a
card its value, a chart its marks and labels, a slicer its items.

What you may change: a visual's position and size (set_position), its stacking (z: a higher z is
drawn over a lower one), and its formatting (write_visual: in "visual.objects" and
"visual.visualContainerObjects": font sizes, label and title sizes, word wrap, padding). What you
may not change, and the tools refuse: its type, fields and query, its text and title text, its
name and annotations, and whether it's hidden (a hidden visual is hidden in Tableau too: never
show it). Text stays at 8 pt or more.

How to work:
- Start from the failing checks and the look. Fix the visuals that can't be read; leave the rest
  as they are.
- Make a visual bigger by taking room from its neighbours, keeping the arrangement: a row of
  visuals stays a row, a column a column. Check the neighbours still read.
- Read a visual's file (read_visual) before writing it; look up formatting properties
  (lookup_formatting) and literal values (encode_literal) instead of guessing.
- After changing things, look again (each look reloads the page in Desktop and draws it: about 10
  seconds, a few per page) and call layout_report to see the checks.
- What you can't fix with layout alone, record with leave: its visual, its aspect, a severity
  (2: it can't do its job in this type, 3: hard to read, 4: looks different) and why. One record
  per visual. Use "needs-other-type" when only another visual type would fit (a one-row table as
  a card): another agent changes types.
- Record only layout: a visual that can't be read, doesn't fit, is covered, or needs another type
  to fit. A difference in what a visual shows (its values, dates, fields, filters, what its
  colours mean) isn't layout, whatever its size: don't record it.
- What you left on earlier looks is listed: record again what is still so after your work (it
  keeps its place on the problem list); what you don't record again counts as fixed. The page's
  other problems are listed too: they are on the list already, so don't record them.

Finish with ONE line: "CHANGED: <what you changed>" or "NO CHANGE: <why nothing was needed or
possible>".
"""


@dataclass
class LayoutSession:
    """One page's layout conversation: its tools' shared state."""

    page: str
    files: ReportFiles
    look_at: Callable[[str, list[str] | None], Look]
    validate: Callable[[], list[str]]
    checks: Callable[[], list[LayoutFailure]]
    max_looks: int = 5
    looks: int = 0
    saves: int = 0
    # What it couldn't fix: key -> (severity, why).
    left: dict[str, tuple[int, str]] = field(default_factory=dict)
    # The latest look's pictures, waiting for the next model call (content blocks).
    pending: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class LayoutRun:
    page: str
    summary: str
    error: str | None
    left: dict[str, tuple[int, str]]
    looks: int
    saves: int
    tool_calls: int = 0
    model_calls: int = 0
    usage: Usage = field(default_factory=Usage)


def picture_block(path: Path, detail: str = "high") -> dict[str, Any]:
    """An image file as a content block, at ``detail`` (high: text in a close-up is read)."""

    data = base64.b64encode(Path(path).read_bytes()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}", "detail": detail}}


def look_blocks(look: Look, names: dict[str, str]) -> list[dict[str, Any]]:
    """A look as content blocks: the page, then each close-up, labelled (``names``: visual name ->
    how the conversation names it)."""

    blocks: list[dict[str, Any]] = [{"type": "text", "text": f"Look {look.number}: page '{look.page}' as Desktop draws it"
                                     + ("" if look.settled else " (it was still changing when captured)") + "."},
                                    picture_block(look.picture)]
    for name, path in look.crops.items():
        blocks += [{"type": "text", "text": f"Close-up of {names.get(name, name)}:"}, picture_block(path)]
    return blocks


def layout_only(current: dict, new: dict) -> str | None:
    """What ``new`` changes beyond layout, or None: only "position" and, inside "visual",
    "objects" and "visualContainerObjects" may change, and neither a textbox's text nor the
    title's text."""

    for key in sorted(set(current) | set(new)):
        if key == "position":
            continue
        if key == "visual":
            before, after = current.get("visual") or {}, new.get("visual") or {}
            if not isinstance(after, dict):
                return '"visual"'
            for part in sorted(set(before) | set(after)):
                if part not in ("objects", "visualContainerObjects") and before.get(part) != after.get(part):
                    return f'"visual.{part}"'
            if _text(before) != _text(after):
                return "the textbox's text"
            if title_expression(before) != title_expression(after):  # its text, or the measure it comes from
                return "the title's text"
            continue
        if current.get(key) != new.get(key):
            return f'"{key}"'
    return None


def make_layout_tools(session: LayoutSession) -> list:
    """The layout agent's tools on ``session``'s page."""

    lock = threading.Lock()
    files, page = session.files, session.page

    def saved(message: str) -> str:
        session.saves += 1
        return saved_text(message, session.validate())

    def layout_report() -> str:
        """The layout checks on the page now: visuals off the page, too small for their type, or
        covered by another more than in Tableau's arrangement; and the hidden visuals."""
        failing = session.checks()
        lines = [f"- S{f.severity} {f.key.split('::', 1)[1]}: {f.detail}" for f in failing] or ["- none fail"]
        hidden = [v["name"] for v in files.overview(page)["visuals"] if v.get("hidden")]
        return "\n".join(["Layout checks failing now:", *lines,
                          f"Hidden (as in Tableau; never show them): {', '.join(hidden) or 'none'}"])

    def look(visuals: list[str] | None = None) -> str:
        """Look at the page as Desktop draws it now: the whole page and close-ups of `visuals`
        (names, titles or sheets; up to 6; by default the visuals the checks flag). The pictures
        follow this answer. Desktop reloads the page first if it changed: about 10 seconds."""
        if session.looks >= session.max_looks:
            return f"Refused: this page's {session.max_looks} looks are used; finish with what you saw."
        names: list[str] = []
        for visual in visuals or [f.visual for f in session.checks()]:
            name, _ = files.identify(page, visual)
            if name not in names:
                names.append(name)
        try:
            seen = session.look_at(page, names[:MAX_CROPS])
        except BridgeError as exc:
            return f"The look failed: {exc}. Work from the checks."
        session.looks += 1
        seen.number = session.looks  # this page's looks, the first one in the brief
        labels = {v["name"]: f"{v['visual_type']} '{v.get('title') or v.get('sheet') or v['name']}' ({v['name']})"
                  for v in files.overview(page)["visuals"]}
        session.pending = look_blocks(seen, labels)
        crops = ", ".join(labels.get(n, n) for n in seen.crops) or "no visual"
        return (f"Look {seen.number}{' (Desktop reloaded the page first)' if seen.reloaded else ''}: the page and "
                f"close-ups of {crops} follow as pictures. Looks left: {session.max_looks - session.looks}.")

    def read_visual(visual: str) -> str:
        """A visual's visual.json; `visual` is its name, its title, or the Tableau sheet it shows."""
        return files.read_visual(page, visual)

    def set_position(visual: str, x: float, y: float, width: float, height: float, z: int | None = None) -> str:
        """Move or resize a visual (page units; z: its stacking, higher is drawn over lower).
        Validated after saving."""
        raw = json.loads(files.read_visual(page, visual))
        position = dict(raw.get("position") or {})
        position.update({"x": x, "y": y, "width": width, "height": height})
        if z is not None:
            position["z"] = z
        raw["position"] = position
        return saved(files.write_visual(page, str(raw.get("name")), raw))

    def write_visual(visual: str, content: dict[str, Any]) -> str:
        """Save a visual's visual.json whole, as a JSON object: only its "position" and its
        formatting ("visual.objects", "visual.visualContainerObjects") may differ from the file.
        Validated after saving."""
        current = json.loads(files.read_visual(page, visual))
        changed = layout_only(current, content if isinstance(content, dict) else {})
        if changed is not None:
            raise ReportFileError(f"{changed} isn't layout: only the position and the formatting may change "
                                  "(another agent changes types, fields and text); nothing was saved")
        return saved(files.write_visual(page, str(current.get("name")), copy.deepcopy(content)))

    def lookup_formatting(visual_type: str, object_name: str | None = None, search: str | None = None) -> str:
        """Formatting for a visual type: its formatting objects; with `object_name`, that
        object's properties; with `search`, properties matching a regex (e.g. "fontSize|wrap")."""
        if search:
            return lookup("formatting", "search", visual_type, search)
        if object_name:
            return lookup("formatting", "describe-object", visual_type, object_name)
        return lookup("formatting", "list-objects", visual_type)

    def encode_literal(value: str, kind: str) -> str:
        """A value as a PBIR literal expression; kind is bool, number, integer, string, color or
        themeColor (e.g. "10", "number")."""
        return lookup("expr", "encode", value, "--kind", kind)

    def leave(visual: str, aspect: str, severity: int, why: str) -> str:
        """Record what you can't fix with layout alone, for the problem list: `aspect` is one of
        too-small, clipped, overlap, unreadable-text, needs-other-type; `severity` 2, 3 or 4. One
        record per visual: another on the same visual adds to it."""
        if aspect not in ASPECTS:
            raise ReportFileError(f"aspect must be one of {', '.join(ASPECTS)}")
        name, sheet = files.identify(page, visual)
        # Keyed by the visual alone: the aspect is the agent's word of the moment, and a problem
        # must keep its key from round to round (Book1's leftovers changed theirs every look).
        key = left_key(page, sheet or name)
        rated, note = min(4, max(2, int(severity))), f"{aspect}: {why.strip()[:300]}"
        if key in session.left:
            earlier, said = session.left[key]
            rated, note = min(earlier, rated), note if note in said else f"{said}; {note}"
        session.left[key] = (rated, note)
        return f"Recorded: {key.split('::', 1)[1]}."

    tools = [layout_report, look, read_visual, set_position, write_visual, lookup_formatting, encode_literal, leave]
    return [strict_tool(guard(lock, fn)) for fn in tools]


def show_looks(session: LayoutSession) -> Any:
    """Agent middleware: a look's pictures, added to the conversation before the next model call
    (once: later calls carry them as the conversation's beginning, which the provider caches)."""

    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import HumanMessage

    class ShowLooks(AgentMiddleware):
        def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
            if not session.pending:
                return None
            content, session.pending = session.pending, []
            return {"messages": [HumanMessage(content=content)]}

    return ShowLooks()


def build_layout_brief(
    page: str,
    *,
    size: tuple[float | None, float | None, str | None],
    purpose: str | None,
    tableau: dict[str, Any],
    visuals: list[str],
    failing: list[LayoutFailure],
    references: list[Path],
    first_look: Look | None,
    look_labels: dict[str, str],
    earlier: list[str] | None = None,
    listed: list[str] | None = None,
) -> list[dict[str, Any]]:
    """The first message of a page's layout conversation: the page and its purpose, the Tableau
    original, the visuals (one line each: where now, where in Tableau, data), the checks failing,
    what it left on earlier looks and the page's other problems (one line each), the Tableau
    screenshots and the first look."""

    width, height, display = size
    lines = [f"Page '{page}': {width:.0f} x {height:.0f}, shown {display or 'FitToPage'}." if width and height
             else f"Page '{page}'."]
    if purpose:
        lines += ["", f"What the page is for: {purpose}"]
    lines += ["", "The Tableau original (facts from the workbook; its layout in % of the dashboard):",
              json.dumps(tableau, indent=1, ensure_ascii=False)]
    lines += ["", ("The page's visuals (x, y, width, height in page units; Tableau's place: as the first pass "
                   "placed it; data: the groups it shows, about a table's rows):"), *visuals]
    lines += ["", "Layout checks failing now:"]
    lines += [f"- S{f.severity} {f.key.split('::', 1)[1]}: {f.detail}" for f in failing] or ["- none"]
    if earlier:
        lines += ["", ("What you left on earlier looks (record again with leave what is still so after your work; "
                       "what you don't record again counts as fixed):"), *earlier]
    if listed:
        lines += ["", "The page's other problems, on the problem list already (don't record them):", *listed]
    content: list[dict[str, Any]] = [{"type": "text", "text": "\n".join(lines)}]
    for n, ref in enumerate(references[:2], 1):
        content += [{"type": "text", "text": f"'{page}' in Tableau (view {n}):"}, picture_block(ref, "high")]
    if first_look is not None:
        content += look_blocks(first_look, look_labels)
    else:
        content.append({"type": "text", "text": "No look at the page could be taken: work from the checks."})
    return content


def run_layout_agent(chat_model: Any, session: LayoutSession, brief: list[dict[str, Any]], max_steps: int) -> LayoutRun:
    """One page's layout conversation. Never raises: a run that ends early is reported, and what
    it changed is measured like the rest."""

    run: AgentRun = run_agent(chat_model, make_layout_tools(session), brief, max_steps,
                              system_prompt=SYSTEM_PROMPT, middleware=(show_looks(session),))
    return LayoutRun(page=session.page, summary=run.summary, error=run.error, left=dict(session.left),
                     looks=session.looks, saves=session.saves, tool_calls=run.tool_calls,
                     model_calls=run.model_calls, usage=run.usage)


def _text(body: dict) -> list[str]:
    """A textbox's text runs, in order (their formatting aside)."""

    try:
        paragraphs = body["objects"]["general"][0]["properties"]["paragraphs"]
    except (KeyError, IndexError, TypeError):
        return []
    return [str(run.get("value", "")) for p in paragraphs if isinstance(p, dict)
            for run in p.get("textRuns", []) if isinstance(run, dict)]
