"""A run saved as it goes, so it can pause and resume (the owner's decisions, 2026-12-14).

LangGraph saves the graph's state after every step to a checkpointer; a run that pauses
(``nodes.pause``: its budget spent, or the LLM stopped answering) is resumed from there, in this
process or a later one. The checkpoints of a run are a SQLite file in its folder
(``<out>/.t2pbi/checkpoints.sqlite``), one thread per run.

The state holds our own types (the Tableau and Power BI IRs, problems, rounds...). LangGraph's
serializer reads them back only when they are on its allowlist (it warns, and will refuse in a
later version, otherwise), so the allowlist is every type the state's fields can hold, found by
walking :class:`MigrationState`: a new field's types are covered without a list to keep.
"""

from __future__ import annotations

import dataclasses
import enum
import sqlite3
import typing
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import BaseModel

# Where a run keeps what it needs to pause and resume: its checkpoints, its spending, its settings.
RUN_DIR = ".t2pbi"
CHECKPOINTS = "checkpoints.sqlite"
# One run per output folder, so one thread.
THREAD_ID = "migration"


def run_dir(out_dir: str | Path) -> Path:
    return Path(out_dir) / RUN_DIR


def state_types() -> set[type]:
    """Every class of ours a :class:`MigrationState` field can hold (models, dataclasses, enums)."""

    from t2pbi.graph.state import MigrationState

    found: set[type] = set()

    def walk(annotation: object) -> None:
        for arg in typing.get_args(annotation):
            walk(arg)
        if not isinstance(annotation, type) or annotation in found:
            return
        if not annotation.__module__.startswith("t2pbi."):
            return
        if issubclass(annotation, BaseModel):
            found.add(annotation)
            for field in annotation.model_fields.values():
                walk(field.annotation)
        elif dataclasses.is_dataclass(annotation):
            found.add(annotation)
            for name, hint in typing.get_type_hints(annotation).items():
                del name
                walk(hint)
        elif issubclass(annotation, enum.Enum):
            found.add(annotation)

    walk(MigrationState)
    return found


def serializer():
    """LangGraph's serializer, allowed to read back the state's own types."""

    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    return JsonPlusSerializer(allowed_msgpack_modules=sorted((t.__module__, t.__name__) for t in state_types()))


def clear(out_dir: str | Path) -> None:
    """Forget a run saved in ``out_dir``: a new run there starts from nothing."""

    for suffix in ("", "-wal", "-shm"):
        (run_dir(out_dir) / f"{CHECKPOINTS}{suffix}").unlink(missing_ok=True)


@contextmanager
def saver(out_dir: str | Path) -> Iterator[object]:
    """The run's checkpointer, open for as long as the run runs."""

    from langgraph.checkpoint.sqlite import SqliteSaver

    folder = run_dir(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(folder / CHECKPOINTS, check_same_thread=False)
    try:
        yield SqliteSaver(conn, serde=serializer())
    finally:
        conn.close()
