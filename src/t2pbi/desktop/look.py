"""A look at a report page as Power BI Desktop draws it, for the layout agent: the page, and crops
of chosen visuals (t2pbi.refine.layout_agent, DEVLOG 2026-12-09).

What a capture shows (measured on hr_attrition, 2026-12-09): the report canvas left of the
Filters pane, whose border is a 1 px grey line, and the page in it as its ``displayOption`` says:
``FitToPage`` scales it to fit the canvas and centres it (1920 x 1080 in a 1316 x 802 canvas:
scale 0.685, 31 px from the top); ``ActualSize`` draws it at its size, centred (a 320 x 240 tooltip
page). At ``LOOK_SCALE`` 2 everything is twice as many pixels, and text in a crop is sharp.

Desktop reloads a report from disk in about 3.5 s, keeping its data, and draws a page in about
5 s. A look reloads only when the report's files changed since Desktop last read them: never
right after Desktop opened the project, which has read them.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from t2pbi.desktop import bridge
from t2pbi.desktop.capture import MAX_SHOTS, capture_settled
from t2pbi.fidelity.project import Page, read_project

Box = tuple[float, float, float, float]
Rect = tuple[int, int, int, int]  # left, top, right, bottom, in a capture's pixels

# Pixels per screen pixel in a look's capture.
LOOK_SCALE = 2
# The Filters pane's width at scale 1, when its border can't be found in the capture.
_PANE_WIDTH = 201
# The pane's border: a grey line down the whole capture.
_BORDER_GREY = (179, 179, 179)
# Page units of the page around a visual kept in its crop.
_CROP_MARGIN = 8.0


@dataclass
class Look:
    """One look at a page: the page cut from the capture, and its visuals' crops (visual name ->
    file)."""

    number: int
    page: str
    picture: Path
    crops: dict[str, Path] = field(default_factory=dict)
    reloaded: bool = False
    settled: bool = True
    seconds: float = 0.0


def report_fingerprint(project_dir: Path) -> str:
    """A hash of the report's definition files: it changes when any page or visual does."""

    digest = hashlib.sha256()
    for path in sorted(Path(project_dir).glob("*.Report/definition/**/*.json")):
        digest.update(path.relative_to(project_dir).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def page_fingerprint(project_dir: Path, page_id: str) -> str:
    """A hash of one page's files (its page.json and visuals): it changes when the page does."""

    digest = hashlib.sha256()
    for folder in Path(project_dir).glob(f"*.Report/definition/pages/{page_id}"):
        for path in sorted(folder.rglob("*.json")):
            digest.update(path.relative_to(folder).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def viewport_width(image) -> int:
    """The width of the report canvas in a capture: up to the Filters pane's border."""

    width, height = image.size
    rgb = image.convert("RGB")
    rows = [height // 4, height // 2, 3 * height // 4]

    def border(x: int) -> bool:
        return all(_near(rgb.getpixel((x, y)), _BORDER_GREY) for y in rows)

    for x in range(width - 1, width // 2, -1):
        if border(x):
            while border(x - 1):  # 2 px wide at scale 2: the canvas ends at its left edge
                x -= 1
            return x
    return max(1, width - _PANE_WIDTH * max(1, round(height / 802)))


def page_rect(canvas: tuple[int, int], page_size: tuple[float, float], display: str | None, scale: float) -> Rect:
    """Where the page is drawn in a canvas of ``canvas`` pixels (width, height) at ``scale``."""

    (cw, ch), (pw, ph) = canvas, page_size
    if display == "ActualSize":
        s = scale
    elif display == "FitToWidth":
        s = cw / pw
    else:  # FitToPage, Desktop's default
        s = min(cw / pw, ch / ph)
    w, h = pw * s, ph * s
    left = max(0.0, (cw - w) / 2)
    top = 0.0 if display == "FitToWidth" else max(0.0, (ch - h) / 2)
    return (round(left), round(top), round(left + w), round(top + h))


def crop_rects(rect: Rect, page_size: tuple[float, float], boxes: dict[str, Box]) -> dict[str, Rect]:
    """Each visual's box on the page (page units) as a rectangle of the capture, with a margin,
    kept inside the page."""

    left, top, right, bottom = rect
    sx, sy = (right - left) / page_size[0], (bottom - top) / page_size[1]
    found = {}
    for name, (x, y, w, h) in boxes.items():
        x1, y1 = left + (x - _CROP_MARGIN) * sx, top + (y - _CROP_MARGIN) * sy
        x2, y2 = left + (x + w + _CROP_MARGIN) * sx, top + (y + h + _CROP_MARGIN) * sy
        x1, y1, x2, y2 = max(left, round(x1)), max(top, round(y1)), min(right, round(x2)), min(bottom, round(y2))
        if x2 - x1 >= 2 and y2 - y1 >= 2:
            found[name] = (x1, y1, x2, y2)
    return found


class PageLooker:
    """Looks at the pages of the project in ``project_dir``, open in Desktop ``pid``, which has
    read its files as they are now (it was just opened). Reloads Desktop before a look when the
    report's files changed since; :meth:`sync` does so without a look."""

    def __init__(
        self,
        pid: int,
        project_dir: Path,
        work: Path,
        *,
        reload: Callable[[int], None] | None = None,
        capture: Callable[..., object] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.pid, self.project_dir, self.work = pid, Path(project_dir), Path(work)
        # The Bridge's, looked up when used (so a run's fakes apply).
        self._reload = reload or (lambda pid: bridge.reload(pid))
        self._capture = capture or (lambda *args, **kwargs: capture_settled(*args, **kwargs))
        self.clock = clock
        self.read = report_fingerprint(self.project_dir)
        self.looks = 0

    def stale(self) -> bool:
        """Whether the report's files changed since Desktop last read them."""

        return report_fingerprint(self.project_dir) != self.read

    def sync(self) -> bool:
        """Make Desktop read the report's files if they changed; whether it had to. Raises
        :class:`bridge.BridgeError` if the reload fails."""

        now = report_fingerprint(self.project_dir)
        if now == self.read:
            return False
        self._reload(self.pid)
        self.read = now
        return True

    def look(self, page_name: str, visuals: list[str] | None = None) -> Look:
        """Capture page ``page_name`` (its display name) and crop ``visuals`` (names) from it.
        Raises :class:`bridge.BridgeError` if Desktop can't reload or capture it."""

        from PIL import Image

        started = self.clock()
        reloaded = self.sync()
        page = _page(self.project_dir, page_name)
        self.looks += 1
        folder = self.work / f"look-{self.looks}"
        folder.mkdir(parents=True, exist_ok=True)
        raw = folder / "capture.png"
        shot = self._capture(self.pid, page.name, raw, max_shots=min(3, MAX_SHOTS), scale=LOOK_SCALE)
        with Image.open(raw) as image:
            canvas = (viewport_width(image), image.size[1])
            size = (page.width or 1920.0, page.height or 1080.0)
            rect = page_rect(canvas, size, page.display_option, LOOK_SCALE)
            picture = folder / "page.png"
            image.crop(rect).save(picture)
            boxes = {v.name: v.position for v in page.visuals
                     if v.position is not None and (visuals is None or v.name in visuals)}
            crops = {}
            for name, box in crop_rects(rect, size, boxes).items():  # type: ignore[arg-type]
                crops[name] = folder / f"{name}.png"
                image.crop(box).save(crops[name])
        return Look(self.looks, page_name, picture, crops, reloaded, bool(getattr(shot, "settled", True)),
                    round(self.clock() - started, 1))


def _page(project_dir: Path, display_name: str) -> Page:
    page = read_project(project_dir).page(display_name)
    if page is None:
        raise bridge.BridgeError(f"no page named {display_name!r}")
    return page


def _near(pixel, target, tolerance: int = 8) -> bool:
    return all(abs(a - b) <= tolerance for a, b in zip(pixel[:3], target, strict=False))
