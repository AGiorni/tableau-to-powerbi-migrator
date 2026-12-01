"""Worksheet titles from Tableau's formatted-text runs."""

from __future__ import annotations

from xml.sax.saxutils import quoteattr

import pytest
from lxml import etree

from t2pbi.parse.tableau_parser import _parse_title


def _title(*runs: str):
    xml = "".join(f"<run>{_escape(r)}</run>" for r in runs)
    ws = etree.fromstring(
        f"<worksheet name={quoteattr('Sheet')}><layout-options><title><formatted-text>{xml}"
        "</formatted-text></title></layout-options></worksheet>"
    )
    return _parse_title(ws, "Sheet")[0]


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@pytest.mark.parametrize(
    ("runs", "title"),
    [
        # Tableau's paragraph mark: "Æ" before a newline or space, often a run of its own.
        (("Historical reference", "Æ\n", "Bookings by day"), "Historical reference Bookings by day"),
        (("Use Forecast for Large Deals", "Æ ", "$<[Parameters].[Parameter 3]>"), "Use Forecast for Large Deals $"),
        (("Æ ",), None),  # a title of nothing but the mark: no custom title
        (("<Sheet Name>", "Æ"), "Sheet"),  # at the end
        (("ÆBLE sales",), "ÆBLE sales"),  # a real Æ, inside a word, stays
    ],
)
def test_the_paragraph_mark_is_not_part_of_the_title(runs, title):
    assert _title(*runs) == title
