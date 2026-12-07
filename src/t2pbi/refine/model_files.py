"""The semantic model's TMDL as the refinement agent may read and write it: one object at a time.

The report side (:mod:`t2pbi.refine.report_files`) is edited a whole file at a time; a table's TMDL
file also holds its data columns and its Power Query partition, which the agent has no reason to
touch. So the agent reads and writes single objects, and this module puts each in its place:

- tables are found by the name their file declares (``table 'Sales | 2024'``), never by file name,
  since names Windows forbids are written under a cleaned file name;
- a file is split into its top-level objects: a line one tab deep (with the ``///`` description
  lines above it) and every deeper or blank line under it;
- only **measures** and **calculated columns** (``column 'Name' = <DAX>``) are written or deleted.
  A data column comes from the source and a partition holds the source query: both are refused.
  A measure may replace a calculated column of the same name and the other way round, which is how
  a dimension calculation that the first pass made a measure becomes a column;
- writes are textual, so a kept change diffs only its own lines (re-serializing through
  Microsoft's TMDL serializer would rewrite every file in its own style).

Every write is checked afterwards by the validators and, with Desktop open, by the model engine
(:mod:`t2pbi.validate.model_engine`); the review step decides whether the change is kept.
"""

from __future__ import annotations

import hashlib
import re
import textwrap
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from t2pbi.validate.model_engine import Definition

_TAB = "\t"
_NAME = r"(?:'((?:[^']|'')+)'|([^\s=']+))"
_TABLE_LINE = re.compile(rf"^table {_NAME}\s*$")
_OBJECT_LINE = re.compile(rf"^(\w+)(?:\s+{_NAME})?\s*(=.*)?$")
# Object kinds that have a name; anything else one tab deep is a property of the table.
_NAMED_KINDS = {"column", "measure", "partition", "hierarchy", "annotation", "calculationGroup",
                "changedProperty", "extendedProperty"}
WRITABLE = ("measure", "column")


class ModelFileError(ValueError):
    """A read or write was refused; the message says why and what to do instead."""


@dataclass
class TmdlObject:
    """One top-level object of a table file: lines ``[start, end)``, descriptions included."""

    kind: str
    name: str
    calculated: bool  # a measure, or a column defined by an expression
    start: int
    end: int
    text: str

    @property
    def expression(self) -> str:
        """The object's DAX: the text after ``=``, or the deeper-indented lines under the header."""

        return object_expression(self.text)


@dataclass
class _Table:
    name: str
    path: Path
    lines: list[str]
    objects: list[TmdlObject]


class ModelFiles:
    """The table files of one migrated project folder (the one holding ``<name>.pbip``)."""

    def __init__(self, project_dir: str | Path) -> None:
        root = Path(project_dir)
        models = list(root.glob("*.SemanticModel"))
        if len(models) != 1:
            raise ModelFileError(f"expected one .SemanticModel folder in {root}, found {len(models)}")
        self.definition = models[0] / "definition"
        self.tables_dir = self.definition / "tables"

    # ---------------------------------------------------------------- reading

    def tables(self) -> list[str]:
        return [t.name for t in self._tables()]

    def objects(self, table: str) -> list[dict]:
        """A table's measures and columns: kind, name, and whether it's calculated."""

        return [
            {"kind": o.kind, "name": o.name, "calculated": o.calculated}
            for o in self._table(table).objects if o.kind in WRITABLE
        ]

    def find(self, table: str, name: str) -> TmdlObject | None:
        """The measure or column ``name`` of ``table`` as it is in the file (its descriptions
        included), or None when there is no such table or object."""

        try:
            return self._object(self._table(table), name)
        except ModelFileError:
            return None

    def read_object(self, table: str, name: str) -> str:
        found = self._object(self._table(table), name)
        if found is None:
            raise ModelFileError(f"no measure or column {name!r} on table {table!r}; it has {self._names(table)}")
        return _dedent_object(found.text)

    # ---------------------------------------------------------------- writing

    def write_object(self, table: str, tmdl: str) -> str:
        """Add a measure or calculated column to ``table``, or replace the one of the same name."""

        target = self._table(table)
        new = _parse_snippet(tmdl)
        same = self._object(target, new.name)
        if same is not None and same.kind == "column" and not same.calculated:
            raise ModelFileError(
                f"{new.name!r} is a data column of {table!r} (it comes from the source); give the "
                "calculation another name"
            )
        if new.kind == "measure":
            for other in self._tables():
                if other.name != target.name and self._object(other, new.name, kinds=("measure",)) is not None:
                    raise ModelFileError(
                        f"a measure {new.name!r} is already on table {other.name!r} (measure names are "
                        "unique in the model); change it there, or delete it first"
                    )
        lines = list(target.lines)
        body = new.text.splitlines()
        if same is not None:
            lines[same.start:same.end] = body
            done = f"replaced {same.kind} {new.name!r}" + (f" with a {new.kind}" if same.kind != new.kind else "")
        else:
            at = next((o.start for o in target.objects if o.kind == "partition"), len(lines))
            while at > 0 and not lines[at - 1].strip():
                at -= 1  # after the last object, before the blank lines that separate it
            lines[at:at] = ["", *body]
            done = f"added {new.kind} {new.name!r}"
        _write(target.path, lines)
        return f"{done} on table {target.name!r}"

    def delete_object(self, table: str, name: str) -> str:
        target = self._table(table)
        found = self._object(target, name)
        if found is None:
            raise ModelFileError(f"no measure or column {name!r} on table {table!r}; it has {self._names(table)}")
        if not found.calculated:
            raise ModelFileError(f"{name!r} is a data column (it comes from the source); it can't be deleted")
        lines = list(target.lines)
        end = found.end
        while end < len(lines) and not lines[end].strip():
            end += 1  # the blank lines that separated it
        del lines[found.start:end]
        _write(target.path, lines)
        return f"deleted {found.kind} {name!r} from table {target.name!r}"

    def pending_definitions(self, committed: Callable[[Path], str | None]) -> list[Definition]:
        """The measures and calculated columns added or changed since the last commit, for the
        model engine to check (Desktop shows the model as committed). ``committed`` gives a file's
        text at the last commit, or None if it wasn't there."""

        pending = []
        for table in self._tables():
            text = committed(table.path)
            before = {
                o.name: o for o in split_objects(text.splitlines() if text is not None else [])
                if o.kind in WRITABLE
            }
            for obj in table.objects:
                if obj.kind not in WRITABLE or not obj.calculated:
                    continue
                old = before.get(obj.name)
                if old is not None and old.text == obj.text:
                    continue
                pending.append(Definition(
                    table=table.name, name=obj.name, kind=obj.kind, expression=obj.expression,
                    in_model=old.kind if old is not None else None,
                ))
        return pending

    # ---------------------------------------------------------------- internals

    def _tables(self) -> list[_Table]:
        found = []
        for path in sorted(self.tables_dir.glob("*.tmdl")):
            lines = path.read_text(encoding="utf-8").splitlines()
            name = next((_name(m) for m in map(_TABLE_LINE.match, lines) if m), path.stem)
            found.append(_Table(name=name, path=path, lines=lines, objects=split_objects(lines)))
        return found

    def _table(self, table: str) -> _Table:
        tables = self._tables()
        found = next((t for t in tables if t.name == table), None)
        if found is None:
            raise ModelFileError(f"no table {table!r}; tables are {[t.name for t in tables]}")
        return found

    @staticmethod
    def _object(table: _Table, name: str, kinds: tuple[str, ...] = WRITABLE) -> TmdlObject | None:
        return next((o for o in table.objects if o.kind in kinds and o.name == name), None)

    def _names(self, table: str) -> list[str]:
        return [o["name"] for o in self.objects(table)]


def split_objects(lines: list[str]) -> list[TmdlObject]:
    """The top-level objects of a table file's lines (everything one tab deep)."""

    objects: list[TmdlObject] = []
    pending_doc: int | None = None  # where the ``///`` lines above the next object start
    current: TmdlObject | None = None

    def close(at: int) -> None:
        nonlocal current
        if current is None:
            return
        end = at
        while end > current.start and not lines[end - 1].strip():
            end -= 1
        current.end = end
        current.text = "\n".join(lines[current.start:end])
        objects.append(current)
        current = None

    for i, line in enumerate(lines):
        top = line.startswith(_TAB) and not line.startswith(_TAB * 2) and line.strip()
        if not top:
            continue
        close(i)
        stripped = line.strip()
        if stripped.startswith("///"):
            pending_doc = i if pending_doc is None else pending_doc
            continue
        match = _OBJECT_LINE.match(stripped)
        kind = match.group(1) if match else ""
        start = pending_doc if pending_doc is not None else i
        pending_doc = None
        if match and kind in _NAMED_KINDS and (match.group(2) or match.group(3)):
            calculated = kind == "measure" or (kind == "column" and bool(match.group(4)))
            current = TmdlObject(kind=kind, name=_name(match, 2), calculated=calculated, start=start, end=i, text="")
        else:
            current = TmdlObject(kind="property", name=stripped, calculated=False, start=start, end=i, text="")
    close(len(lines))
    return objects


def object_expression(text: str) -> str:
    """The DAX of an object's TMDL text, as it is in the file (one tab deep): the text after the
    header's ``=``, or the body below it, two levels deeper than the object (one level deeper than
    its properties, as TOM requires) or fenced in triple backticks."""

    lines = [line for line in text.splitlines() if not line.strip().startswith("///")]
    match = _OBJECT_LINE.match(lines[0].strip()) if lines else None
    if not match or not match.group(4):
        return ""
    head = match.group(4)[1:].strip()
    if head and head != "```":
        return head
    body: list[str] = []
    for line in lines[1:]:
        if head == "```":
            if line.strip() == "```":
                break
        elif line.strip() and not line.startswith(_TAB * 3):
            break  # a property (formatString: ...) one level under the object
        body.append(line)
    return textwrap.dedent("\n".join(body)).strip()


def model_fingerprint(project_dir: str | Path) -> str:
    """A hash of the model's definition files: equal fingerprints, the same model."""

    return _fingerprint(project_dir, "*.SemanticModel")


def report_fingerprint(project_dir: str | Path) -> str:
    """A hash of the report's definition files: equal fingerprints, the same report."""

    return _fingerprint(project_dir, "*.Report")


def _fingerprint(project_dir: str | Path, folders: str) -> str:
    digest = hashlib.sha256()
    for folder in sorted(Path(project_dir).glob(folders)):
        definition = folder / "definition"
        for path in sorted(p for p in definition.rglob("*") if p.is_file()):
            digest.update(path.relative_to(definition).as_posix().encode())
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    return digest.hexdigest()[:16]


def tmdl_name(name: str) -> str:
    """A name as TMDL writes it: quoted when it has spaces or reserved characters."""

    return f"'{name.replace(chr(39), chr(39) * 2)}'" if re.search(r"[\s.=:']", name) else name


def _parse_snippet(tmdl: str) -> TmdlObject:
    """The one measure or calculated column the agent wrote, at the level it takes in the file."""

    lines = textwrap.dedent(tmdl.strip("\n")).rstrip().splitlines()
    if not lines:
        raise ModelFileError("empty TMDL; write one measure or calculated column")
    tabbed = [_TAB + line if line.strip() else "" for line in lines]
    objects = split_objects(tabbed)
    if len(objects) != 1:
        raise ModelFileError(
            "write exactly one object, its header unindented and its properties indented one tab under "
            "it, e.g.\nmeasure 'Profit Ratio' = DIVIDE(SUM(Orders[Profit]), SUM(Orders[Sales]))\n"
            "\tformatString: 0.0%"
        )
    new = objects[0]
    if new.kind not in WRITABLE:
        raise ModelFileError(f"only measures and calculated columns can be written, not {new.kind!r}")
    if new.kind == "column" and not new.calculated:
        raise ModelFileError(
            "a column without an expression is a data column (it comes from the source); write a "
            "calculated column: column 'Name' = <DAX>, with dataType and summarizeBy under it"
        )
    if not new.expression:
        raise ModelFileError(f"{new.kind} {new.name!r} has no expression after '='")
    return new


def _dedent_object(text: str) -> str:
    """An object's text with its first tab of indentation removed (as the agent writes it)."""

    return "\n".join(line[1:] if line.startswith(_TAB) else line for line in text.splitlines())


def _name(match: re.Match, group: int = 1) -> str:
    quoted, bare = match.group(group), match.group(group + 1)
    return quoted.replace("''", "'") if quoted else bare


def _write(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="")
