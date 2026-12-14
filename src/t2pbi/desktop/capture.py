"""Screenshots of report pages that have finished drawing: a picture is kept only once the page is
done, its visuals' queries answered and its visuals at rest.

What a Desktop Bridge snapshot does (measured on copies of Book1, DEVLOG 2026-12-08):

- **A round trip.** A snapshot of a page other than the one Desktop is showing switches to it,
  draws it, captures it and switches back, every time. An Azure Map reloads its tiles and pans to
  fit its data again on each capture: consecutive captures of Book1's dashboard differed by
  3-19 %. In a Desktop *opened on* that page they agreed at 0.00 %. The page Desktop shows can't
  be changed from outside: the Bridge has no such method, and a report reload ignores a new
  ``activePageName``; only opening the project applies it.
- **Each visual sends its own query when its page is drawn**, the visuals of a page in parallel.
  A snapshot waits for them only about 30 s, then captures a loading spinner, and two such
  captures agree (0.003 % apart): a still-loading page looks settled.
- **Returning to the opening page doesn't cancel the page's queries; drawing another page does.**
  Desktop sends a cancelled query again later, by itself. A result that arrives after the capture
  is cached: the next capture of that page draws it at once.

So a page is drawn once, its own visuals' queries are waited for (:class:`t2pbi.desktop.session.
PageCapturer`, at most ``MAX_PAGE_WAIT``), and then it is captured until two captures in a row
differ by less than ``SETTLED_CHANGE`` of their pixels (:func:`capture_settled`). A page that
never gets there is returned **unsettled**: its picture is evidence of nothing, and callers don't
judge it (a moving map would otherwise read as a better or worse migration at random).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from t2pbi.desktop import bridge

# Share of pixels that may differ between two captures of a settled page (anti-aliasing, a caret).
SETTLED_CHANGE = 0.005
# A pixel counts as changed when its grey level moves by more than this (0-255).
_VISIBLE_STEP = 16
# Captures per page before giving up on it settling (each takes about 5 s).
MAX_SHOTS = 5
# Seconds a page's own visuals may take to load, from its first draw, before it is captured anyway
# (the owner's 3 minutes, 2026-12-08).
MAX_PAGE_WAIT = 180.0
# A visual whose query takes this many seconds or more is reported as slow to load.
SLOW_VISUAL = 5.0


@dataclass(frozen=True)
class VisualLoad:
    """How long one visual's query took in Desktop's model engine."""

    visual: str  # its title, else its name
    visual_type: str
    seconds: float
    done: bool  # False: still loading when the page was captured

    def describe(self) -> str:
        if self.done:
            return f"its query took about {self.seconds:.0f} s in Desktop's model engine"
        return f"still loading after {self.seconds:.0f} s, when the page was captured anyway"


@dataclass(frozen=True)
class Capture:
    path: Path
    settled: bool
    shots: int
    # Share of pixels that changed between the last two captures (1.0 if their sizes differ).
    change: float
    # Why an unsettled page can't be judged ("" when settled).
    reason: str = ""
    # Taken in a Desktop opened on the page, not in the run's Desktop.
    own_desktop: bool = False
    # The page's slow visuals (SLOW_VISUAL or more), and any still loading when it was captured.
    load_times: tuple[VisualLoad, ...] = ()
    # Visuals on the page that query data (0 when not known): if all of them were still loading,
    # the picture shows nothing to judge.
    data_visuals: int = 0

    @property
    def loading(self) -> list[str]:
        """The visuals still loading when the page was captured: they may show blank or a spinner."""

        return [load.visual for load in self.load_times if not load.done]


def changed_share(a: Path, b: Path) -> float:
    """Share of pixels that visibly differ between two images (1.0 if their sizes differ)."""

    from PIL import Image, ImageChops

    with Image.open(a) as first, Image.open(b) as second:
        if first.size != second.size:
            return 1.0
        diff = ImageChops.difference(first.convert("L"), second.convert("L"))
        counts = diff.histogram()
        return sum(counts[_VISIBLE_STEP + 1 :]) / (first.size[0] * first.size[1])


def capture_settled(
    pid: int, page_id: str, out: Path, *, max_shots: int = MAX_SHOTS, threshold: float = SETTLED_CHANGE,
    scale: float = 1.0,
) -> Capture:
    """Capture page ``page_id`` of Desktop ``pid`` to ``out`` until two captures in a row agree;
    ``scale``: pixels per screen pixel (2 draws text sharp enough to read in a crop).

    ``out`` holds the last capture either way. Raises :class:`bridge.BridgeError` if a capture
    fails.
    """

    out.parent.mkdir(parents=True, exist_ok=True)
    previous = out.with_name(f"{out.stem}.previous{out.suffix}")
    bridge.screenshot_page(pid, page_id, out, scale=scale)
    shots, change = 1, 1.0
    try:
        while shots < max_shots:
            out.replace(previous)
            bridge.screenshot_page(pid, page_id, out, scale=scale)
            shots += 1
            change = changed_share(previous, out)
            if change < threshold:
                return Capture(out, settled=True, shots=shots, change=change)
        return Capture(out, settled=False, shots=shots, change=change, reason=(
            f"the page never stopped changing ({change:.0%} of its pixels still moving after "
            f"{shots} captures), so its picture can't be judged"
        ))
    finally:
        previous.unlink(missing_ok=True)
