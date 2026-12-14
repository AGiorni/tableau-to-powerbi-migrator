"""A look at a page as Desktop draws it (desktop.look): where the page is in a capture, the crops
of its visuals, and a reload only when the report's files changed since Desktop read them."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw

from t2pbi.desktop.look import PageLooker, crop_rects, page_rect, viewport_width

CANVAS_GREY, PANE_BORDER, WHITE = (229, 229, 229), (179, 179, 179), (255, 255, 255)


def _capture(path: Path, size=(1517, 802), border=1316, page=(0, 31, 1316, 771), border_width=1) -> Path:
    """A capture as Desktop's: the canvas, the page on it, the Filters pane right of a grey line."""

    image = Image.new("RGB", size, CANVAS_GREY)
    draw = ImageDraw.Draw(image)
    draw.rectangle((page[0], page[1], page[2] - 1, page[3] - 1), fill=(247, 247, 247))
    draw.rectangle((border, 0, border + border_width - 1, size[1] - 1), fill=PANE_BORDER)
    draw.rectangle((border + border_width, 0, size[0] - 1, size[1] - 1), fill=WHITE)
    image.save(path)
    return path


def test_the_page_is_found_where_desktop_draws_it(tmp_path):
    # Measured on hr_attrition (2026-12-09): 1920 x 1080 fit to a 1316 x 802 canvas, centred.
    with Image.open(_capture(tmp_path / "a.png")) as image:
        assert viewport_width(image) == 1316
    assert page_rect((1316, 802), (1920, 1080), "FitToPage", 1) == (0, 31, 1316, 771)
    # At scale 2 the pane's border is 2 px wide: the canvas ends at its left edge.
    with Image.open(_capture(tmp_path / "b.png", size=(3034, 1604), border=2632, border_width=2)) as image:
        assert viewport_width(image) == 2632
    # A tooltip page is drawn at its size, centred.
    assert page_rect((1316, 802), (320, 240), "ActualSize", 1) == (498, 281, 818, 521)
    assert page_rect((2632, 1604), (320, 240), "ActualSize", 2) == (996, 562, 1636, 1042)
    # A fixed-size dashboard taller than the canvas's shape: fit by its height, centred across.
    assert page_rect((1316, 802), (1450, 950), "FitToPage", 1) == (46, 0, 1270, 802)


def test_a_visuals_crop_has_a_margin_and_stays_on_the_page():
    rect = (0, 31, 1316, 771)  # 1920 x 1080 at 0.685
    crops = crop_rects(rect, (1920, 1080), {"a": (100, 100, 200, 100), "edge": (1900, 1000, 100, 100),
                                            "nothing": (5000, 5000, 10, 10)})
    assert crops["a"] == (63, 94, 211, 174)  # (100 - 8) x 0.685 ... (300 + 8) x 0.685
    assert crops["edge"][2:] == (1316, 771)
    assert "nothing" not in crops  # wholly off the page: nothing to show


def _project(tmp_path: Path) -> Path:
    page = tmp_path / "B.Report" / "definition" / "pages" / "p1"
    (page / "visuals" / "v1").mkdir(parents=True)
    (page / "page.json").write_text(json.dumps({"name": "p1", "displayName": "viz", "width": 1920, "height": 1080,
                                                "displayOption": "FitToPage"}), encoding="utf-8")
    (page / "visuals" / "v1" / "visual.json").write_text(json.dumps({
        "name": "v1", "position": {"x": 100, "y": 100, "width": 200, "height": 100, "z": 0},
        "visual": {"visualType": "tableEx"}}), encoding="utf-8")
    return page / "visuals" / "v1" / "visual.json"


def test_a_look_reloads_desktop_only_when_the_files_changed(tmp_path):
    visual = _project(tmp_path)
    reloads, captures = [], []

    def capture(pid, page_id, out, **kwargs):
        captures.append((page_id, kwargs["scale"]))
        _capture(out, size=(3034, 1604), border=2632, page=(0, 61, 2632, 1541), border_width=2)
        return SimpleNamespace(settled=True)

    looker = PageLooker(7, tmp_path, tmp_path / "work", reload=reloads.append, capture=capture)

    first = looker.look("viz", ["v1"])
    assert (first.number, first.reloaded, reloads) == (1, False, [])  # Desktop has just read the files
    assert captures == [("p1", 2)]
    with Image.open(first.picture) as page, Image.open(first.crops["v1"]) as crop:
        assert page.size == (2632, 1480)
        assert crop.size == (296, 159)  # 216 x 116 page units at 1.371

    visual.write_text(visual.read_text(encoding="utf-8").replace('"height": 100', '"height": 160'), encoding="utf-8")
    assert looker.stale()
    second = looker.look("viz")
    assert (second.reloaded, reloads) == (True, [7])
    assert not looker.stale() and looker.sync() is False  # nothing changed since: no reload
