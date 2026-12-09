"""A run's own pages, for whoever inspects it afterwards: ``costs.md`` (time, calls, tokens, cost)
and the LLM health box that opens a run's ``README.md`` (every LLM failure, or that there were
none). Rendered from :meth:`t2pbi.observe.recorder.RunRecorder.summary`; used by
``scripts/run_example.py``.
"""

from __future__ import annotations


def duration(seconds: float) -> str:
    """``1 h 04 min``, ``4 min 10 s``, ``12.3 s``."""

    if seconds >= 3600:
        return f"{int(seconds // 3600)} h {int(seconds % 3600 // 60):02d} min"
    if seconds >= 60:
        return f"{int(seconds // 60)} min {int(seconds % 60):02d} s"
    return f"{seconds:.1f} s"


def health_markdown(summary: dict) -> list[str]:
    """The LLM health box: never silent about a failure (the owner's call, 2026-12-09)."""

    llm, health = summary["llm"], summary["health"]
    lines = ["## LLM health", ""]
    if health["clean"]:
        return [*lines, f"**All {llm['calls']} model calls were answered, and every answer was used.**"]
    lines += [
        (f"**LLM PROBLEMS:** {health['failed_calls']} failed call(s), {health['retried_attempts']} retried "
         f"attempt(s), {health['unusable_answers']} answer(s) that couldn't be used, {health['invalid_tool_calls']} "
         f"tool call(s) with invalid arguments; {llm['answered']} of {llm['calls']} calls answered."), "",
        "| At | Phase | Step | Kind | What |", "|---|---|---|---|---|",
    ]
    lines += [f"| {duration(f['at'])} | {f['phase']} | {f['step']} | {f['kind']} | {_cell(f['what'])} |"
              for f in health["failures"]]
    return lines


def health_console(name: str, summary: dict) -> str:
    """The same, for the terminal (plain ASCII: the Windows console can't print everything)."""

    llm, health = summary["llm"], summary["health"]
    if health["clean"]:
        return f"{name}: LLM OK - all {llm['calls']} calls answered and used."
    lines = [(f"{name}: LLM PROBLEMS - {health['failed_calls']} failed call(s), {health['retried_attempts']} "
              f"retried attempt(s), {health['unusable_answers']} unusable answer(s), {health['invalid_tool_calls']} "
              "invalid tool call(s):")]
    lines += [f"  [{f['phase']} / {f['step']}] {f['kind']}: {f['what']}"[:240] for f in health["failures"]]
    return "\n".join(lines).encode("ascii", "replace").decode("ascii")


def costs_markdown(title: str, summary: dict, model: str) -> str:
    llm, usage = summary["llm"], summary["llm"]["usage"]
    priced = llm["cost"] is not None
    out = [f"# Costs and effort: {title}", "",
           f"Total time **{duration(summary['seconds'])}**; model `{model}`; "
           f"{llm['calls']} model call(s), {_tokens(usage)}"
           + (f"; estimated cost **${llm['cost']:.2f}**." if priced else
              ". Cost: no prices set (`T2PBI_PRICE_*` in `.env`): tokens only."), ""]

    out += ["## Time, by phase", "", "| Phase | Time | Steps |", "|---|---|---|"]
    for phase, entry in summary["phases"].items():
        steps = ", ".join(f"{name} {duration(s)}" for name, s in entry["steps"].items())
        out.append(f"| {phase} | {duration(entry['seconds'])} | {steps} |")
    out += ["", "## Time, by kind of work", "", "| Work | Time | Share |", "|---|---|---|"]
    total = sum(summary["activity"].values()) or 1.0
    out += [f"| {work} | {duration(s)} | {s / total:.0%} |" for work, s in summary["activity"].items()]

    out += ["", "## Model calls and tokens, by step", "",
            "| Step | Calls | Failed | Time in calls | Input | Cached | Output | Reasoning |",
            "|---|---|---|---|---|---|---|---|"]
    for step, e in sorted(llm["by_step"].items(), key=lambda kv: -kv[1]["usage"]["input"]):
        u = e["usage"]
        out.append(f"| {step} | {e['calls']} | {e['failed']} | {duration(e['seconds'])} | {u['input']:,} | "
                   f"{u['cached']:,} | {u['output']:,} | {u['reasoning']:,} |")
    out += ["", "## Tokens, by phase", "", "| Phase | Input | Cached | Output | Reasoning |"
            + (" Cost |" if priced else ""), "|---|---|---|---|---|" + ("---|" if priced else "")]
    for phase, u in llm["by_phase"].items():
        cost = llm["cost_by_phase"].get(phase)
        out.append(f"| {phase} | {u['input']:,} | {u['cached']:,} | {u['output']:,} | {u['reasoning']:,} |"
                   + (f" ${cost:.2f} |" if priced and cost is not None else ""))

    out += ["", "## Tool calls (the development agent's), by tool", ""]
    if summary["tools"]:
        out += ["| Tool | Calls | Failed | Time |", "|---|---|---|---|"]
        out += [f"| {name} | {e['calls']} | {e['failed']} | {duration(e['seconds'])} |"
                for name, e in summary["tools"].items()]
    else:
        out.append("None.")
    out += ["", *health_markdown(summary)]
    return "\n".join(out) + "\n"


def _tokens(usage: dict) -> str:
    return (f"{usage['input'] + usage['output']:,} tokens (input {usage['input']:,}, of which cached "
            f"{usage['cached']:,}; output {usage['output']:,}, of which reasoning {usage['reasoning']:,})")


def _cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")
