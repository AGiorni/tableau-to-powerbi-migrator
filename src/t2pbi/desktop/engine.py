"""What Desktop's model engine is computing for the report while its pages are captured.

Each visual sends its own DAX query when its page is drawn; the visuals of one page query in
parallel. The engine lists the commands it is running in two DMVs, read through the Authoring
MCP (:meth:`t2pbi.desktop.modeling.ModelingServer.queries_running`). An :class:`EngineWatch`
polls them in a background thread for as long as pages are being captured, and its
:class:`QueryLog` keeps when each query started and ended. A page's capture waits for the
queries that belong to its own visuals (:func:`belongs`), and times them (DEVLOG 2026-12-08).
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any, Self

from t2pbi.desktop.modeling import EngineQuery, ModelingError, ModelingServer

# Seconds between two looks at the engine.
POLL = 2.0
# Two sightings of the same query on the same session start within this many seconds of each other
# (the engine's elapsed time and the poll's clock don't tick together).
_SAME_START = 2.0

# 'Table'[Name], Table[Name] or [Name] in DAX: quotes doubled in a quoted table, ] doubled in a name.
_REFERENCE = re.compile(r"(?:'((?:[^']|'')+)'|\b([A-Za-z_][\w.]*))?\[((?:[^\]]|\]\])+)\]")

Reference = tuple[str, str]  # (table or "" when the query doesn't name it, name), lower case


def query_references(text: str) -> frozenset[Reference]:
    """The columns and measures a DAX query names, as ``(table, name)`` in lower case."""

    found = set()
    for quoted, bare, name in _REFERENCE.findall(text):
        table = quoted.replace("''", "'") if quoted else bare
        found.add((table.lower(), name.replace("]]", "]").lower()))
    return frozenset(found)


@dataclass(frozen=True)
class VisualFields:
    """The fields one visual binds: what its query names."""

    name: str
    label: str  # its title, else its name
    visual_type: str
    measures: frozenset[Reference]
    columns: frozenset[Reference]


def visual_fields(visual: Any) -> VisualFields:
    """The measures and columns a report visual (:class:`t2pbi.fidelity.project.Visual`) binds."""

    measures: set[Reference] = set()
    columns: set[Reference] = set()

    def walk(node: Any, kind: str | None = None) -> None:
        if isinstance(node, dict):
            entity = node.get("Expression", {}).get("SourceRef", {}).get("Entity") if isinstance(node.get("Expression"), dict) else None
            if entity and "Property" in node:
                (measures if kind == "Measure" else columns).add((entity.lower(), str(node["Property"]).lower()))
            if "Level" in node and isinstance(node.get("Expression"), dict):
                hierarchy = node["Expression"].get("Hierarchy", {})
                level_entity = hierarchy.get("Expression", {}).get("SourceRef", {}).get("Entity") if isinstance(hierarchy, dict) else None
                if level_entity:
                    columns.add((level_entity.lower(), str(node["Level"]).lower()))
            for key, value in node.items():
                walk(value, key if key in ("Measure", "Column") else kind)
        elif isinstance(node, list):
            for item in node:
                walk(item, kind)

    for fields in visual.roles.values():
        walk(fields)
    return VisualFields(visual.name, visual.title or visual.name, visual.visual_type,
                        frozenset(measures), frozenset(columns))


def _matches(query: frozenset[Reference], fields: Iterable[Reference]) -> int:
    """How many of ``fields`` the query names (a query's unqualified [Name] matches by name)."""

    names = {name for table, name in query if not table}
    return sum(1 for ref in fields if ref in query or ref[1] in names)


def belongs(refs: frozenset[Reference], visuals: Iterable[VisualFields]) -> bool:
    """Does a query with these references come from one of these visuals? A measure shared with
    another page counts: that page's query is then waited for too."""

    return any(_matches(refs, v.measures) or _matches(refs, v.columns) for v in visuals)


def visual_of(refs: frozenset[Reference], visuals: Iterable[VisualFields]) -> VisualFields | None:
    """The visual a query most likely comes from: the one whose measures, then columns, it names most."""

    best, score = None, (0, 0)
    for visual in visuals:
        candidate = (_matches(refs, visual.measures), _matches(refs, visual.columns))
        if candidate > score:
            best, score = visual, candidate
    return best


@dataclass
class QueryLife:
    """One report query, from its first sighting to its last."""

    spid: str
    text: str
    refs: frozenset[Reference]
    started: float  # on the watch's clock: when the engine says it began
    last_seen: float
    elapsed: float  # seconds the engine had spent on it at its last sighting
    ended: bool = False


@dataclass
class QueryLog:
    """Every report query seen across polls of the engine."""

    lives: list[QueryLife] = field(default_factory=list)

    def update(self, now: float, rows: Iterable[EngineQuery]) -> None:
        """Record one poll taken at ``now``: a query still running is the same life; one that is
        no longer listed has ended. A query Desktop sends again is a new life."""

        seen: set[int] = set()
        for row in rows:
            started = now - row.elapsed
            life = next((q for q in self.lives if not q.ended and q.spid == row.spid and q.text == row.text
                         and abs(q.started - started) <= _SAME_START), None)
            if life is None:
                life = QueryLife(row.spid, row.text, query_references(row.text), started, now, row.elapsed)
                self.lives.append(life)
            life.last_seen, life.elapsed = now, max(life.elapsed, row.elapsed)
            seen.add(id(life))
        for life in self.lives:
            if not life.ended and id(life) not in seen:
                life.ended = True

    def running(self) -> list[QueryLife]:
        return [q for q in self.lives if not q.ended]


class EngineWatch:
    """Polls the model engine of Desktop ``pid`` every ``poll`` seconds in a background thread,
    through one Authoring MCP session, while the ``with`` block runs.

    ``available`` is False when the engine couldn't be reached: callers then go by the pictures
    alone. The thread has an event loop of its own, so it works from synchronous code and from
    inside a running loop alike.
    """

    def __init__(self, pid: int, poll: float = POLL, clock: Callable[[], float] = time.monotonic) -> None:
        self.pid, self.poll, self.clock = pid, poll, clock
        self.log = QueryLog()
        self.available = False
        self.error: str | None = None
        self._last_poll = float("-inf")  # when the latest completed poll began
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"engine-watch-{pid}", daemon=True)

    def __enter__(self) -> Self:
        self._thread.start()
        with self._cond:  # until the first poll, or the failure to connect
            self._cond.wait_for(lambda: self.available or self.error is not None or not self._thread.is_alive(), timeout=120)
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=30)

    def fresh_poll(self, after: float, timeout: float = 60.0) -> bool:
        """Wait for a poll that began after ``after``; False if none came (the watch stopped)."""

        with self._cond:
            return self._cond.wait_for(lambda: self._last_poll > after or not self.available, timeout=timeout) \
                and self.available

    def running(self) -> list[QueryLife]:
        with self._cond:
            return [replace(q) for q in self.log.running()]

    def lives(self) -> list[QueryLife]:
        with self._cond:
            return [replace(q) for q in self.log.lives]

    def _run(self) -> None:
        try:
            asyncio.run(self._poll())
        except Exception as exc:  # noqa: BLE001 - an unreachable engine: captures go by pixels alone
            with self._cond:
                self.error = str(exc) or type(exc).__name__
                self.available = False
                self._cond.notify_all()

    async def _poll(self) -> None:
        async with ModelingServer() as server:
            await server.connect_desktop(self.pid)
            while not self._stop.is_set():
                began = self.clock()
                try:
                    rows = await server.queries_running()
                except ModelingError as exc:
                    raise ModelingError(f"the engine stopped answering: {exc}") from exc
                with self._cond:
                    self.log.update(began, rows)
                    self._last_poll = began
                    self.available = True
                    self._cond.notify_all()
                waited = 0.0
                while waited < self.poll and not self._stop.is_set():
                    await asyncio.sleep(0.2)
                    waited += 0.2
