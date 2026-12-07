"""What Power BI Desktop says when it refuses a project, as evidence a person or the agent can use.

Desktop refuses a project it can't load with an "Issues were found" dialog, and nothing else says
why. Found on 2026-12-07 (DEVLOG), with a project made to hold a circular dependency:

- The dialog's text is web content: UI Automation sees only empty panes.
- Desktop's trace logs stay empty unless the user turns tracing on in Desktop's options.
- "Copy details to clipboard" would overwrite the user's clipboard, so it isn't used.
- An image of the dialog's window (PrintWindow on its handle: that window only, never the screen)
  holds all of it, the culprits by name included: "A circular dependency was detected:
  Orders[Cycle B], Orders[Cycle A], Orders[Cycle B]."

So the evidence is that image and its text, read by Windows' own OCR engine
(``Windows.Media.Ocr``, on this machine, about two seconds) from a three-times enlarged copy, with
the dialog's dark theme inverted (its small light text is misread otherwise: "Cyde B"). The
objects the text names are then matched to the model's own names, so one misread letter can't
send anyone looking for an object that doesn't exist. Windows only; anything that can't run
leaves its part empty.
"""

from __future__ import annotations

import difflib
import os
import re
import subprocess
import sys
from pathlib import Path

from pydantic import BaseModel, Field

# One window of process $env:T2PBI_PID, titled $env:T2PBI_TITLE (a top-level window or one inside
# them), printed to $env:T2PBI_IMAGE. Prints the image's path when it was written.
_CAPTURE_SCRIPT = r"""
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes, System.Drawing
Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class T2pbiWin {
  [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr hwnd, IntPtr hdc, uint flags);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hwnd, out RECT rect);
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
}
"@
$AE = [System.Windows.Automation.AutomationElement]
$scope = [System.Windows.Automation.TreeScope]
$byPid = New-Object System.Windows.Automation.PropertyCondition($AE::ProcessIdProperty, [int]$env:T2PBI_PID)
$isWindow = New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty, [System.Windows.Automation.ControlType]::Window)
foreach ($main in $AE::RootElement.FindAll($scope::Children, $byPid)) {
  foreach ($w in @($main) + @($main.FindAll($scope::Children, $isWindow))) {
    if ($w.Current.Name -ne $env:T2PBI_TITLE) { continue }
    $hwnd = [IntPtr]$w.Current.NativeWindowHandle
    if ($hwnd -eq [IntPtr]::Zero) { continue }
    $r = New-Object T2pbiWin+RECT
    [T2pbiWin]::GetWindowRect($hwnd, [ref]$r) | Out-Null
    $width = $r.Right - $r.Left; $height = $r.Bottom - $r.Top
    if ($width -le 0 -or $height -le 0) { continue }
    $bmp = New-Object System.Drawing.Bitmap $width, $height
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $hdc = $g.GetHdc()
    [T2pbiWin]::PrintWindow($hwnd, $hdc, 2) | Out-Null
    $g.ReleaseHdc($hdc); $g.Dispose()
    $bmp.Save($env:T2PBI_IMAGE, [System.Drawing.Imaging.ImageFormat]::Png); $bmp.Dispose()
    $env:T2PBI_IMAGE
    exit 0
  }
}
"""

# The text of image $env:T2PBI_IMAGE, one line per line, read by Windows' OCR engine from a copy
# three times the size, inverted when the image is dark (light text on dark reads worse).
# Windows PowerShell 5.1 only: it has the WinRT projection that PowerShell 7 dropped.
_OCR_SCRIPT = r"""
Add-Type -AssemblyName System.Drawing, System.Runtime.WindowsRuntime
$src = [System.Drawing.Bitmap]::FromFile($env:T2PBI_IMAGE)
$sum = 0.0; $n = 0
for ($x = 0; $x -lt $src.Width; $x += 7) { for ($y = 0; $y -lt $src.Height; $y += 7) {
  $sum += $src.GetPixel($x, $y).GetBrightness(); $n++ } }
$dark = $n -gt 0 -and ($sum / $n) -lt 0.5
$scale = 3
$big = New-Object System.Drawing.Bitmap ($src.Width * $scale), ($src.Height * $scale)
$g = [System.Drawing.Graphics]::FromImage($big)
$g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
$attrs = New-Object System.Drawing.Imaging.ImageAttributes
if ($dark) {
  $m = New-Object System.Drawing.Imaging.ColorMatrix
  $m.Matrix00 = -1; $m.Matrix11 = -1; $m.Matrix22 = -1; $m.Matrix40 = 1; $m.Matrix41 = 1; $m.Matrix42 = 1
  $attrs.SetColorMatrix($m)
}
$g.DrawImage($src, (New-Object System.Drawing.Rectangle 0, 0, $big.Width, $big.Height), 0, 0, $src.Width, $src.Height, [System.Drawing.GraphicsUnit]::Pixel, $attrs)
$g.Dispose(); $src.Dispose()
$prepared = [System.IO.Path]::Combine([System.IO.Path]::GetTempPath(), "t2pbi-ocr-" + [guid]::NewGuid() + ".png")
$big.Save($prepared, [System.Drawing.Imaging.ImageFormat]::Png); $big.Dispose()
try {
  $null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
  $null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
  $null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
  $asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
  })[0]
  function Await($op, [Type]$type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($op)); $task.Wait() | Out-Null; $task.Result
  }
  $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($prepared)) ([Windows.Storage.StorageFile])
  $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
  $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
  $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
  $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
  if ($engine -ne $null) {
    $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    foreach ($line in $result.Lines) { $line.Text }
  }
  $stream.Dispose()
} finally { Remove-Item -LiteralPath $prepared -ErrorAction SilentlyContinue }
"""

# Dialog lines that are buttons and links, not the message.
_CHROME = {"copy details to clipboard", "close", "x", "ok"}
# "Table[Name]" or "'Table'[Name]" in the text; the table part is trimmed to a known table later.
_REFERENCE = re.compile(r"(?:'([^']{1,120})'|([^\[\],:;'\n]{1,120}))\[([^\]\n]{1,200})\]")


class DesktopRefusal(BaseModel):
    """Why Desktop wouldn't open a project, as far as it says."""

    title: str = Field(description="The dialog's title, e.g. 'Issues were found'.")
    text: str | None = Field(default=None, description="The dialog's message, read from its image.")
    objects: list[str] = Field(default_factory=list, description="Model objects the message names, as 'Table[Name]'.")
    image: str | None = Field(default=None, description="An image of the dialog, for a person or the agent to read.")

    @property
    def summary(self) -> str:
        """One line for a report: the message when it could be read, else the title."""

        return self.text or f"Desktop showed '{self.title}' (its message couldn't be read; see the image)"


def capture_dialog(pid: int, title: str, out: Path) -> Path | None:
    """An image of process ``pid``'s window titled ``title``, saved at ``out``; None if there is
    no such window or it can't be printed."""

    if sys.platform != "win32":
        return None
    out.parent.mkdir(parents=True, exist_ok=True)
    written = _powershell(_CAPTURE_SCRIPT, T2PBI_PID=str(int(pid)), T2PBI_TITLE=title, T2PBI_IMAGE=str(out))
    return out if written and out.is_file() else None


def read_dialog_text(image: Path, title: str = "") -> str | None:
    """The message in a dialog's image (its title, buttons and links left out), or None when
    Windows' OCR can't run or reads nothing."""

    if sys.platform != "win32" or not image.is_file():
        return None
    lines = _powershell(_OCR_SCRIPT, T2PBI_IMAGE=str(image)) or ""
    skip = _CHROME | {"", title.strip().lower()}
    message = " ".join(line.strip() for line in lines.splitlines() if line.strip().lower() not in skip)
    # OCR reads the I of "BI" as an l or a 1 in this font.
    return re.sub(r"\bPower B[l1|]\b", "Power BI", message) or None


def match_objects(text: str, known: dict[str, list[str]]) -> tuple[str, list[str]]:
    """The model objects ``text`` names, each matched to its real name in ``known`` (table ->
    its columns and measures), and the text with those names written as in the model. A name that
    matches nothing closely is left as read."""

    found: list[str] = []
    tables = list(known)

    def replace(match: re.Match) -> str:
        quoted, bare, name = match.group(1), match.group(2), match.group(3)
        # The words before "[" may start with the end of the sentence ("was detected Orders" when
        # the colon was misread): the table is the shortest tail of them that names one.
        words = [quoted] if quoted is not None else bare.split()
        for start in range(len(words)):
            table = _closest(" ".join(words[start:]), tables)
            if table is not None:
                break
        else:
            return match.group(0)
        member = _closest(name, known[table]) or name.strip()
        reference = f"{_dax_table(table)}[{member}]"
        if reference not in found:
            found.append(reference)
        lead = "" if quoted is not None else bare[: len(bare) - len(bare.lstrip())] + " ".join(words[:start])
        return f"{lead}{' ' if lead.strip() else ''}{reference}"

    return _REFERENCE.sub(replace, text), found


def describe_refusal(title: str, image: Path | None, project_dir: Path) -> DesktopRefusal:
    """The refusal as evidence: the dialog's message read from its image, and the objects it names
    matched to the project's model."""

    text = read_dialog_text(image, title) if image is not None else None
    objects: list[str] = []
    if text:
        text, objects = match_objects(text, _model_names(project_dir))
    return DesktopRefusal(title=title, text=text, objects=objects, image=str(image) if image else None)


def _closest(word: str, candidates: list[str]) -> str | None:
    """The candidate ``word`` was read from: itself, or the one clearly closest to it (a misread
    letter or two), never a guess between two that are about as close."""

    word = word.strip()
    if word in candidates:
        return word
    scored = sorted(
        ((difflib.SequenceMatcher(None, word.lower(), c.lower()).ratio(), c) for c in candidates), reverse=True
    )
    if not scored or scored[0][0] < 0.6:
        return None
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.1:
        return None
    return scored[0][1]


def _dax_table(table: str) -> str:
    """A table name as DAX writes it before a column: quoted unless it's a plain identifier."""

    return table if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table) else "'" + table.replace("'", "''") + "'"


def _model_names(project_dir: Path) -> dict[str, list[str]]:
    from t2pbi.refine.model_files import ModelFileError, ModelFiles

    try:
        files = ModelFiles(project_dir)
        return {table: [o["name"] for o in files.objects(table)] for table in files.tables()}
    except (ModelFileError, OSError):
        return {}


def _powershell(script: str, **env: str) -> str | None:
    try:
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False,
            env={**os.environ, **env},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() or None
