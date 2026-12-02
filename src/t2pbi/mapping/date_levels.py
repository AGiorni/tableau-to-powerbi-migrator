"""Tableau date levels as calculated columns.

Tableau puts a *level* of a date on a shelf: a continuous truncation drawn as a time axis
(``tmn:Order Date``, the month of each date) or a discrete part drawn as buckets (``mn:Order
Date``, January to December). Power BI has no per-shelf date level; the model gets a calculated
column per level a workbook uses, named after the date ("Order Date Month Start", "Order Date
Month"), as Microsoft's date-table guidance suggests for "known time filtering and grouping
requirements" (auto date/time is discouraged beyond simple models). Buckets sort by a hidden
number column, so months run January to December; filters on a part (MONTH = 7) filter that
number.
"""

from __future__ import annotations

from dataclasses import dataclass

from t2pbi.ir.powerbi_ir import PBIDataType


@dataclass(frozen=True)
class DateLevel:
    suffix: str  # the column is "<date> <suffix>"
    dax: str  # over the date column, "{d}"
    data_type: PBIDataType
    format_string: str | None = None
    sort_by: str | None = None  # the level whose column orders this one
    hidden: bool = False


_DATE = "DATE(YEAR({d}), MONTH({d}), DAY({d}))"

LEVELS: dict[str, DateLevel] = {
    "yr": DateLevel("Year", "YEAR({d})", PBIDataType.INT64, "0"),
    "qr": DateLevel("Quarter", '"Q" & QUARTER({d})', PBIDataType.STRING),
    "tqr": DateLevel("Quarter Start", "DATE(YEAR({d}), 3 * QUARTER({d}) - 2, 1)", PBIDataType.DATE_TIME, "mmm yyyy"),
    "mn": DateLevel("Month", 'FORMAT({d}, "MMMM")', PBIDataType.STRING, sort_by="mn#"),
    "mn#": DateLevel("Month Number", "MONTH({d})", PBIDataType.INT64, "0", hidden=True),
    "tmn": DateLevel("Month Start", "DATE(YEAR({d}), MONTH({d}), 1)", PBIDataType.DATE_TIME, "mmm yyyy"),
    "wk": DateLevel("Week", "WEEKNUM({d})", PBIDataType.INT64, "0"),
    # Tableau's weeks start on Sunday (WEEKDAY's default numbering).
    "twk": DateLevel("Week Start", f"{_DATE} - WEEKDAY({{d}}) + 1", PBIDataType.DATE_TIME, "d mmm yyyy"),
    "dy": DateLevel("Day", "DAY({d})", PBIDataType.INT64, "0"),
    "tdy": DateLevel("Date", _DATE, PBIDataType.DATE_TIME, "d mmm yyyy"),
    "wd": DateLevel("Weekday", 'FORMAT({d}, "dddd")', PBIDataType.STRING, sort_by="wd#"),
    "wd#": DateLevel("Weekday Number", "WEEKDAY({d})", PBIDataType.INT64, "0", hidden=True),
}
LEVELS["tyr"] = LEVELS["yr"]  # a continuous year is the year

# Shelf codes Tableau writes for a date level (the "#" entries are helper columns only).
SHELF_CODES = frozenset(code for code in LEVELS if not code.endswith("#"))

# A filter on a part keeps members by number (MONTH = 7, a weekday 1-7 from Sunday).
FILTER_LEVELS = {"yr": "yr", "mn": "mn#", "wk": "wk", "dy": "dy", "wd": "wd#"}

# The fidelity scorer's level words -> the column suffixes that show that level.
SUFFIXES_BY_WORD = {
    "year": {"Year"},
    "quarter": {"Quarter", "Quarter Start"},
    "month": {"Month", "Month Start"},
    "week": {"Week", "Week Start"},
    "day": {"Day", "Date"},
    "weekday": {"Weekday"},
}


def level_column(date_column: str, code: str) -> str:
    """The name of the column holding level ``code`` of ``date_column``."""

    return f"{date_column} {LEVELS[code].suffix}"


def needed(code: str) -> list[str]:
    """Level ``code`` and the helper levels its column needs (the one it sorts by)."""

    level = LEVELS[code]
    return [code, *([level.sort_by] if level.sort_by else [])]


def level_dax(code: str, date_ref: str) -> str:
    """The calculated column's DAX: the level of the date, blank for a blank date."""

    return f"IF(ISBLANK({date_ref}), BLANK(), {LEVELS[code].dax.format(d=date_ref)})"
