"""DAX checked by the model engine of a running Power BI Desktop (through the Authoring MCP server).

The TMDL validator checks a model's syntax and structure; only the engine knows whether a measure's
or a calculated column's DAX is right for the model (unknown columns, wrong argument types). Two
checks, each a DAX query the engine validates without loading anything:

- :func:`check_definitions`: measures and calculated columns not yet in the engine's model (the
  refinement agent's edits on disk; Desktop shows the model as it was when it was opened). They
  are defined in the query itself (``DEFINE MEASURE`` / ``DEFINE COLUMN``) and every one is
  referenced, because the engine skips a defined column the query doesn't use (it does check an
  unused measure). A column can't be defined under a name the model already has, so a changed
  column, or a measure becoming a column, is checked under a stand-in name: other definitions
  that refer to it by its own name see the model's old version.
- :func:`model_health`: every measure in the engine's model, so a change that breaks a measure
  elsewhere (it used one that was deleted, say) is seen.

Both take ``validate``: an async callable that returns the engine's error for a DAX query, or
None if it's valid (``ModelingServer.validate_dax`` wrapped by the caller). One query covers
everything; only when it fails is each object checked on its own, to say which is wrong.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

Validate = Callable[[str], Awaitable[str | None]]


@dataclass(frozen=True)
class Definition:
    table: str
    name: str
    kind: str  # "measure" or "column"
    expression: str
    # What the engine's model has under this name on this table ("measure", "column"), if anything.
    in_model: str | None = None


def table_ref(table: str) -> str:
    return "'" + table.replace("'", "''") + "'"


def column_ref(table: str, name: str) -> str:
    return f"{table_ref(table)}[{name.replace(']', ']]')}]"


def definitions_query(definitions: Iterable[Definition]) -> str:
    """One query that defines and references every definition."""

    defines, values = [], []
    for n, d in enumerate(definitions):
        # A measure may redefine one of the same name; a column can't, nor can either take the
        # name of the other kind.
        stand_in = d.in_model is not None and not (d.kind == d.in_model == "measure")
        name = f"__t2pbi_check_{n}" if stand_in else d.name
        ref = column_ref(d.table, name)
        defines.append(f"{'MEASURE' if d.kind == 'measure' else 'COLUMN'} {ref} = {d.expression}")
        values.append(f'"v{n}", ' + (ref if d.kind == "measure" else f"COUNTROWS(VALUES({ref}))"))
    return "DEFINE\n" + "\n".join(f"\t{line}" for line in defines) + "\nEVALUATE ROW(" + ", ".join(values) + ")"


async def check_definitions(validate: Validate, definitions: list[Definition]) -> list[str]:
    """The engine's errors for the definitions, one line per wrong object; empty if all are valid."""

    if not definitions:
        return []
    error = await validate(definitions_query(definitions))
    if error is None:
        return []
    found = []
    for d in definitions:
        own = await validate(definitions_query([d]))
        if own is not None:
            found.append(f"{d.kind} {d.name!r} on table {d.table!r}: {_clean(own)}")
    return found or [f"the changed measures and columns together: {_clean(error)}"]


async def model_health(validate: Validate, measures: dict[str, str]) -> dict[str, str]:
    """Measure -> the engine's error, for every measure of the engine's model that is wrong.
    ``measures`` maps each measure's name to its table."""

    if not measures:
        return {}

    def query(names: list[str]) -> str:
        return "EVALUATE ROW(" + ", ".join(f'"v{n}", {column_ref(measures[m], m)}' for n, m in enumerate(names)) + ")"

    names = sorted(measures)
    if await validate(query(names)) is None:
        return {}
    found = {}
    for name in names:
        error = await validate(query([name]))
        if error is not None:
            found[name] = _clean(error)
    return found


def engine_message(text: str) -> str:
    """The engine's own words in an Authoring MCP error (the server wraps them in JSON)."""

    match = re.search(r'"errorMessage":"((?:[^"\\]|\\.)*)"', text) or re.search(r'"message":"((?:[^"\\]|\\.)*)"', text)
    if not match:
        return text
    try:
        return json.loads(f'"{match.group(1)}"')
    except ValueError:
        return match.group(1)


def _clean(error: str) -> str:
    """Without the position in our generated query, which means nothing to the reader."""

    message = engine_message(error)
    message = re.sub(r"^DAX query (?:validation|execution) failed:\s*", "", message)
    return re.sub(r"^Query \(\d+, \d+\)\s*", "", message).strip()
