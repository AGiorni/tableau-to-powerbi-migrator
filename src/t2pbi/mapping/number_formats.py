"""Tableau number formats -> Power BI format strings.

Tableau keeps a field's format as ``default-format``: a letter for the kind of format (``n``
number, ``c`` currency, ``p`` percentage, ``*`` custom) followed by an Excel-style format string
(``c"$"#,##0,K;("$"#,##0,K)``, ``p0.0%``, ``*+0.0%;-0.0%;=``). Power BI's format strings share
that syntax: digit placeholders, ``,`` as a thousands separator or, before the decimal point, as
scaling by 1000 (``#,##0,,.0M`` shows millions), ``%``, up to three sections (positive; negative;
zero) and an empty section showing nothing. Where they differ is literal text: Power BI reads
letters such as d, h, m, s, and @ & < > !, as format characters, so every literal is quoted.
"""

from __future__ import annotations

# Characters Power BI reads as number formatting (or literally, as Tableau means them).
_NUMBER_CHARS = set("0123456789#.,%;+-() $")
_KINDS = "ncp*"


def power_bi_format(tableau_format: str | None) -> str | None:
    """The Power BI format string for a Tableau number format, or None when there is none (no
    format, an unknown kind, or an empty one)."""

    if not tableau_format or tableau_format[0] not in _KINDS or len(tableau_format) < 2:
        return None
    body = tableau_format[1:]
    out: list[str] = []
    literal: list[str] = []

    def flush() -> None:
        if literal:
            out.append('"' + "".join(literal) + '"')
            literal.clear()

    i = 0
    while i < len(body):
        char = body[i]
        if char == '"':
            end = body.find('"', i + 1)
            end = len(body) if end < 0 else end
            literal.append(body[i + 1:end])
            i = end + 1
            continue
        if char == "\\" and i + 1 < len(body):
            literal.append(body[i + 1])
            i += 2
            continue
        scientific = char in "Ee" and body[i + 1:i + 2] in ("+", "-") and out and out[-1][-1:] in "0#"
        if char in _NUMBER_CHARS or scientific:
            flush()
            out.append(body[i:i + 2] if scientific else char)
            i += 2 if scientific else 1
            continue
        literal.append(char)
        i += 1
    flush()
    result = "".join(out)
    return result if any(c in result for c in "0#") else None
