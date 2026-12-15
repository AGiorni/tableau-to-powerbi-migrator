"""Shared test fixtures: the sample workbooks, a mapping shortcut, fake chat models, and the
``external`` marker for tests that need Microsoft's tools.

``@pytest.mark.external("powerbi-report-author", "tmdl-validate")`` skips a test when a named tool
isn't installed (see CLAUDE.md, "External tools"). In CI, ``T2PBI_REQUIRE_TOOLS=1`` turns that
skip into a failure, so a broken CI setup can't hide behind skipped tests.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field, PrivateAttr

from t2pbi.ingest import load_workbook
from t2pbi.mapping.model_mapper import MappingResult, map_model
from t2pbi.mapping.report import MigrationReport
from t2pbi.parse import parse_workbook
from t2pbi.toolchain import find_dotnet_tool, find_node_tool

SAMPLES = Path(__file__).resolve().parents[1] / "samples"  # one folder per workbook

# How to find each external tool a test may ask for.
_TOOL_FINDERS = {
    "powerbi-report-author": find_node_tool,
    "tmdl-validate": find_dotnet_tool,
}


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "external(*tools): needs these external tools; skipped without them"
    )


def pytest_runtest_setup(item):
    marker = item.get_closest_marker("external")
    if marker is None:
        return
    missing = [tool for tool in marker.args if _TOOL_FINDERS[tool](tool) is None]
    if not missing:
        return
    message = f"needs {', '.join(missing)} (see CLAUDE.md, External tools)"
    if os.getenv("T2PBI_REQUIRE_TOOLS"):
        pytest.fail(f"{message}; T2PBI_REQUIRE_TOOLS is set, so this can't be skipped", pytrace=False)
    pytest.skip(message)


@pytest.fixture(autouse=True)
def _no_real_desktop(monkeypatch):
    """No test launches a real Power BI Desktop: every run now opens one after validation, so a
    test that validates must pass ``use_desktop=False`` or fake Desktop (``fake_desktop``). A test
    that fakes the Bridge itself patches ``_run`` and overrides this."""

    from t2pbi.desktop import bridge, modeling

    def refuse(*args: str, **kwargs: Any) -> dict:
        pytest.fail(
            f"this test reached the real Desktop Bridge ({' '.join(args)}): pass use_desktop=False, "
            "or use the fake_desktop fixture"
        )

    async def no_server(self: Any) -> Any:
        pytest.fail("this test reached the real Authoring MCP server: use the fake_desktop fixture")

    monkeypatch.setattr(bridge, "_run", refuse)
    monkeypatch.setattr(modeling.ModelingServer, "__aenter__", no_server)


class FakeDesktop:
    """Power BI Desktop, faked for the graph: each open gets a new pid from 100.

    Set ``refuses`` (project folder -> a dialog title, or None) to have Desktop refuse the files it
    is given, ``unavailable`` (project folder -> an error, or None) to have it fail for this
    machine's reasons, ``reload_error`` for reloads, ``load_error`` for the data refresh,
    ``broken`` (measure -> error) for the engine's measure check, and ``dax_errors`` for its check
    of the measures and columns an agent saves. A page screenshot is a blank canvas with the Filters
    pane (``screenshots``: each (pid, page id, scale)); the judge's captures are faked apart.
    """

    def __init__(self) -> None:
        self.opened: list[int] = []
        self.closed: list[int] = []
        self.reloads: list[int] = []
        self.screenshots: list[tuple[int, str, float]] = []
        self.refuses: Callable[[Path], str | None] = lambda _dir: None
        self.unavailable: Callable[[Path], str | None] = lambda _dir: None
        self.reload_error: Callable[[int], str | None] = lambda _pid: None
        self.load_error: Callable[[Path], str | None] = lambda _dir: None
        self.broken: dict[str, str] = {}
        self.dax_errors: Callable[[list], list[str]] = lambda _definitions: []
        self.project_dir: Path | None = None
        self._next = 100

    def open_report(self, pbip: Path, timeout: float = 300.0, evidence_dir: Path | None = None) -> int:
        from t2pbi.desktop import bridge

        self.project_dir = Path(pbip).parent
        title = self.refuses(self.project_dir)
        if title:
            raise bridge.ProjectRefused(f"Desktop refused {Path(pbip).name}: it showed '{title}'", title=title)
        error = self.unavailable(self.project_dir)
        if error:
            raise bridge.BridgeError(error)
        pid, self._next = self._next, self._next + 1
        self.opened.append(pid)
        return pid

    def reload(self, pid: int) -> None:
        from t2pbi.desktop import bridge

        self.reloads.append(pid)
        error = self.reload_error(pid)
        if error:
            raise bridge.BridgeError(error)

    def close(self, pid: int) -> None:
        self.closed.append(pid)

    def instance(self, pid: int) -> dict | None:
        """The Bridge's view of a Desktop: one this fake opened and hasn't closed shows the project."""

        if pid in self.opened and pid not in self.closed and self.project_dir is not None:
            pbip = next(self.project_dir.glob("*.pbip"), None)
            return {"pid": pid, "bridgeStatus": "connected", "currentFilePath": str(pbip) if pbip else ""}
        return None

    def instances(self) -> list[dict]:
        return [i for i in (self.instance(pid) for pid in self.opened) if i is not None]

    def screenshot_page(self, pid: int, page_id: str, out_path: Path, scale: float = 1.0) -> Path:
        from PIL import Image, ImageDraw

        self.screenshots.append((pid, page_id, scale))
        k = round(scale)
        image = Image.new("RGB", (1517 * k, 802 * k), (229, 229, 229))
        ImageDraw.Draw(image).rectangle((1316 * k, 0, 1316 * k + k - 1, 802 * k - 1), fill=(179, 179, 179))
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        image.save(out_path)
        return Path(out_path)

    async def load_data(self, _pid: int) -> None:
        from t2pbi.desktop.modeling import ModelingError

        error = self.load_error(self.project_dir) if self.project_dir else None
        if error:
            raise ModelingError(error)

    async def broken_measures(self, _pid: int, _measures: dict[str, str]) -> dict[str, str]:
        return dict(self.broken)

    async def check_model_dax(self, _pid: int, definitions: list) -> list[str]:
        return self.dax_errors(definitions)


@pytest.fixture
def fake_desktop(monkeypatch) -> FakeDesktop:
    """Power BI Desktop faked for the graph (see :class:`FakeDesktop`); the data facts are empty
    and the visual judge isn't asked unless a test patches them."""

    from t2pbi.desktop import bridge
    from t2pbi.graph import nodes

    fake = FakeDesktop()
    for name in ("open_report", "reload", "close", "screenshot_page", "instance", "instances"):
        monkeypatch.setattr(bridge, name, getattr(fake, name))
    monkeypatch.setattr(nodes, "load_data", fake.load_data)
    monkeypatch.setattr(nodes, "broken_measures", fake.broken_measures)
    monkeypatch.setattr(nodes, "check_model_dax", fake.check_model_dax)
    monkeypatch.setattr(nodes, "_data_facts", lambda _pid, _project, pages=None: ({}, {}, None))
    return fake


@pytest.fixture
def superstore_twb() -> Path:
    return SAMPLES / "superstore" / "superstore.twb"


@pytest.fixture
def sales_sql_twb() -> Path:
    return SAMPLES / "sales_sql" / "sales_sql.twb"


@pytest.fixture
def book1_twb() -> Path:
    return SAMPLES / "Book1" / "Book1.twb"


@pytest.fixture
def book1_sheets_twb(tmp_path_factory) -> Path:
    """Book1 without its dashboard: each worksheet is on no dashboard, so each gets a page of its
    own (a sheet on a dashboard is only a visual there). For tests about pages built from one
    sheet, such as the refinement agent's work on them."""

    import re

    text = (SAMPLES / "Book1" / "Book1.twb").read_text(encoding="utf-8")
    text = re.sub(r"<dashboards>.*?</dashboards>", "", text, flags=re.DOTALL)
    text = re.sub(r"<window class='dashboard'.*?</window>", "", text, flags=re.DOTALL)
    text = re.sub(r"<actions>.*?</actions>", "", text, flags=re.DOTALL)
    path = tmp_path_factory.mktemp("book1_sheets") / "Book1.twb"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def book1_hidden_twb() -> Path:
    """Book1 with "Hide All Sheets" on its dashboard: its four worksheets are hidden."""

    return SAMPLES / "Book1_hidden" / "Book1_hidden.twb"


@pytest.fixture
def mapped() -> Callable[[Path], MappingResult]:
    """Factory: workbook path -> its mapped Power BI model (ingest, parse, map_model)."""

    def _mapped(path: Path) -> MappingResult:
        return map_model(parse_workbook(load_workbook(path)), MigrationReport())

    return _mapped


class FakeChat:
    """Stand-in for a LangChain chat model. Records each prompt and answers from ``reply``.

    ``reply`` is one of: a string (always returned), a list of strings (returned in order, the last
    one repeating), a callable ``prompt -> str``, or an exception (raised on every call).
    """

    def __init__(self, reply: str | list[str] | Callable[[str], str] | Exception) -> None:
        self._reply = reply
        self.prompts: list[str] = []

    def invoke(self, messages):
        prompt = messages[-1].content
        self.prompts.append(prompt)
        reply = self._reply
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            return SimpleNamespace(content=reply(prompt))
        if isinstance(reply, list):
            return SimpleNamespace(content=reply[min(len(self.prompts), len(reply)) - 1])
        return SimpleNamespace(content=reply)


@pytest.fixture
def fake_chat() -> type[FakeChat]:
    """The :class:`FakeChat` class, so tests can build one without importing conftest."""

    return FakeChat


class UnavailableChat(BaseChatModel):
    """A LangChain chat model whose service stops answering: the first ``answers`` calls get an
    empty answer, every later one raises ``ModelTimeoutError``, as langchain-openai does when a
    call gets no answer within its time limit. ``calls`` counts the calls that reached it (a call
    the LLM breaker stops never does). Being a real chat model, it reports to the run's
    callbacks, which :class:`FakeChat` doesn't."""

    answers: int = 0
    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "unavailable"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        from langchain_core.exceptions import ModelTimeoutError

        self.calls += 1
        if self.calls <= self.answers:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=""))])
        raise ModelTimeoutError("Request timed out.")


@pytest.fixture
def unavailable_chat() -> type[UnavailableChat]:
    """The :class:`UnavailableChat` class."""

    return UnavailableChat


class ScriptedAgentChat(BaseChatModel):
    """A chat model that plays the refinement agent from a script, one entry per agent run.

    Each run's script is a list of steps: ``(tool_name, args)`` makes a tool call, a list of such
    pairs makes several calls in one message (as real models do), a string is the final answer.
    ``{"invalid": (tool_name, raw_arguments)}``, alone or in a list, is a call whose arguments
    aren't valid JSON, as LangChain records one (in ``invalid_tool_calls``).
    ``args`` may be a function of the tool results so far (``tool_results``, newest last), so a
    script can read a file and write back an edited copy.
    The layout agent (t2pbi.refine.layout_agent), one run per page, plays ``layout_scripts`` the
    same way, its first messages in ``layout_briefs``; without one it changes nothing. Each request
    of a layout run is kept in ``layout_requests`` (its messages), so a test can see the pictures.
    Calls outside the agents (DAX translation, visual routing) get an empty answer, as from a model
    that can't help, so the deterministic fallbacks apply. ``usage`` is the ``usage_metadata`` each
    agent answer reports.
    """

    scripts: list[list[Any]]
    layout_scripts: list[list[Any]] = Field(default_factory=list)
    usage: dict | None = None
    briefs: list[str] = Field(default_factory=list)
    layout_briefs: list[str] = Field(default_factory=list)
    layout_requests: list[list[Any]] = Field(default_factory=list)
    tool_results: list[str] = Field(default_factory=list)
    _runs: dict = PrivateAttr(default_factory=lambda: {"agent": 0, "layout": 0})
    _steps: dict = PrivateAttr(default_factory=lambda: {"agent": 0, "layout": 0})

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        from t2pbi.refine.agent import SYSTEM_PROMPT
        from t2pbi.refine.layout_agent import SYSTEM_PROMPT as LAYOUT_PROMPT

        prompt = messages[0].content if messages and isinstance(messages[0], SystemMessage) else None
        kind = {SYSTEM_PROMPT: "agent", LAYOUT_PROMPT: "layout"}.get(prompt)
        if kind is None:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=""))])
        if not any(isinstance(m, AIMessage) for m in messages):  # a new agent run
            self._runs[kind], self._steps[kind] = self._runs[kind] + 1, 0
            (self.briefs if kind == "agent" else self.layout_briefs).append(messages[1].content[0]["text"])
        else:
            last_ai = max(i for i, m in enumerate(messages) if isinstance(m, AIMessage))
            self.tool_results.extend(str(m.content) for m in messages[last_ai + 1:] if m.type == "tool")
        if kind == "layout":
            self.layout_requests.append(list(messages))
        scripts = self.scripts if kind == "agent" else self.layout_scripts
        run = self._runs[kind]
        script = scripts[run - 1] if run <= len(scripts) else ["NO CHANGE: no script"]
        step = script[min(self._steps[kind], len(script) - 1)]
        self._steps[kind] += 1
        if isinstance(step, str):
            message = AIMessage(content=step)
        else:
            calls = step if isinstance(step, list) else [step]
            ids = [f"{kind}{run}.{self._steps[kind]}.{i}" for i in range(len(calls))]
            message = AIMessage(
                content="",
                tool_calls=[
                    {"name": call[0], "args": call[1](self.tool_results) if callable(call[1]) else call[1], "id": id_}
                    for id_, call in zip(ids, calls, strict=True) if not isinstance(call, dict)
                ],
                invalid_tool_calls=[
                    {"type": "invalid_tool_call", "name": call["invalid"][0], "args": call["invalid"][1], "id": id_,
                     "error": "not valid JSON"}
                    for id_, call in zip(ids, calls, strict=True) if isinstance(call, dict)
                ],
            )
        if self.usage:
            message.usage_metadata = self.usage
        return ChatResult(generations=[ChatGeneration(message=message)])


@pytest.fixture
def scripted_agent_chat() -> type[ScriptedAgentChat]:
    """The :class:`ScriptedAgentChat` class."""

    return ScriptedAgentChat


@pytest.fixture
def first_pass_without(monkeypatch):
    """Make the first pass write a project with some of its own fixes undone, so the refinement
    loop has those problems to work on: ``first_pass_without(titles=["Key Performance
    Indicators"], tooltip_pages=["Tooltip: Profit Ratio by City"])`` titles those sheets' visuals
    with the sheet name and turns those tooltip pages back into ordinary pages, with no host link."""

    import json

    from t2pbi.graph import nodes

    def undo(titles: tuple[str, ...] | list[str] = (), tooltip_pages: tuple[str, ...] | list[str] = ()) -> None:
        original = nodes.assemble_pbip

        def assemble(*args, **kwargs):
            pbip = original(*args, **kwargs)
            pages = list(Path(pbip).parent.glob("*.Report/definition/pages/*/page.json"))
            names = {}
            for page_json in pages:
                page = json.loads(page_json.read_text(encoding="utf-8"))
                names[page["name"]] = page["displayName"]
                if page["displayName"] in tooltip_pages:
                    for key in ("type", "visibility", "pageBinding"):
                        page.pop(key, None)
                    page.update({"displayOption": "FitToPage", "width": 1920, "height": 1080})
                    page_json.write_text(json.dumps(page), encoding="utf-8")
            for visual_json in Path(pbip).parent.glob("*.Report/definition/pages/*/visuals/*/visual.json"):
                data = json.loads(visual_json.read_text(encoding="utf-8"))
                container = data["visual"].get("visualContainerObjects", {})
                page = names[visual_json.parent.parent.parent.name]
                if page in titles and "title" in container:
                    container["title"][0]["properties"]["text"]["expr"]["Literal"]["Value"] = f"'{page}'"
                link = container.get("visualTooltip")
                if link and names.get(link[0]["properties"]["section"]["expr"]["Literal"]["Value"].strip("'")) in tooltip_pages:
                    del container["visualTooltip"]
                visual_json.write_text(json.dumps(data), encoding="utf-8")
            return pbip

        monkeypatch.setattr(nodes, "assemble_pbip", assemble)

    return undo
