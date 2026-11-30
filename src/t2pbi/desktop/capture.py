"""Screenshots of report pages that have finished drawing: a picture is kept only once it holds still.

Desktop says a page is ready to capture before every visual has finished: an Azure Map keeps
loading tiles and panning to fit its data for many seconds after. Measured on Book1's map page
(2026-11-30): 8 captures 5 s apart, and between consecutive ones 6-24 % of the pixels changed,
one caught half-panned with half its tiles. Ordinary pages are stable: the same page captured in
two different Desktops differed by 0.00 %.

So a page is captured until two captures in a row differ by less than ``SETTLED_CHANGE`` of their
pixels. A page that never gets there is returned **unsettled**: its picture is evidence of
nothing, and callers don't judge it (a moving map would otherwise read as a better or worse
migration at random).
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


@dataclass(frozen=True)
class Capture:
    path: Path
    settled: bool
    shots: int
    # Share of pixels that changed between the last two captures (1.0 if their sizes differ).
    change: float

    @property
    def unsettled_reason(self) -> str:
        return (
            f"the page never stopped changing ({self.change:.0%} of its pixels still moving after "
            f"{self.shots} captures), so its picture can't be judged"
        )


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
    pid: int, page_id: str, out: Path, *, max_shots: int = MAX_SHOTS, threshold: float = SETTLED_CHANGE
) -> Capture:
    """Capture page ``page_id`` of Desktop ``pid`` to ``out`` until two captures in a row agree.

    ``out`` holds the last capture either way. Raises :class:`bridge.BridgeError` if a capture
    fails.
    """

    out.parent.mkdir(parents=True, exist_ok=True)
    previous = out.with_name(f"{out.stem}.previous{out.suffix}")
    bridge.screenshot_page(pid, page_id, out)
    shots, change = 1, 1.0
    try:
        while shots < max_shots:
            out.replace(previous)
            bridge.screenshot_page(pid, page_id, out)
            shots += 1
            change = changed_share(previous, out)
            if change < threshold:
                return Capture(out, settled=True, shots=shots, change=change)
        return Capture(out, settled=False, shots=shots, change=change)
    finally:
        previous.unlink(missing_ok=True)
