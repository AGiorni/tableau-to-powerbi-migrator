"""Watching a run: the live log, and the opt-in Phoenix tracing (no server needed here)."""

from __future__ import annotations

import io
import json
from uuid import uuid4

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from t2pbi.graph import MigrationContext, migrate, nodes
from t2pbi.observe import LiveLog, Usage
from t2pbi.observe import phoenix as phoenix_module

KPI = "Key Performance Indicators"


def _retitle(results: list[str]) -> dict:
    data = json.loads(results[-1])
    title = data["visual"]["visualContainerObjects"]["title"][0]["properties"]["text"]["expr"]["Literal"]
    title["Value"] = "'Executive Overview - Profitability'"
    return {"visual": KPI, "page_name": KPI, "content": data}


def test_the_live_log_follows_steps_agent_calls_and_decisions(book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat,
                                                              first_pass_without, fake_desktop):
    first_pass_without(titles=[KPI])  # a problem for the agent to fix
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "validator_failures", lambda _path: {})
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])
    chat = scripted_agent_chat(scripts=[[
        ("read_visual", {"visual": KPI, "page_name": KPI}), ("write_visual", _retitle), "CHANGED: set the title",
    ]])
    out = io.StringIO()
    context = MigrationContext(
        chat_model=chat, refine=True, max_rounds=1, max_translation_attempts=1,
        callbacks=(LiveLog(stream=out, max_round_steps=60),),
    )

    migrate(book1_sheets_twb, tmp_path, context)

    log = out.getvalue().splitlines()
    starts = [line[2:] for line in log if line.startswith("> ")]
    assert starts[0] == "ingest" and starts[-2:] == ["finalize_refine", "write_handover"]
    assert any(line.startswith("  * handover: Handover written") for line in log)
    assert "route_refine" not in starts  # routers aren't steps
    assert any(step.startswith("fix_round: round 1 (") and step.endswith(" problem(s))") for step in starts)
    assert "    model call 1/60" in log
    assert f"      -> read_visual(visual='{KPI}', page_name='{KPI}')" in log
    assert any(line.startswith("      <- read_visual: ") and line.endswith(" characters") for line in log)
    # A whole visual.json is shown by its size, not printed.
    assert any(line.startswith(f"      -> write_visual(visual='{KPI}', page_name='{KPI}', content=<") for line in log)
    assert any("Validation: no errors." in line for line in log)
    assert any(line.startswith("  * problems: Found ") for line in log)  # the list at the start
    assert any(line.startswith("  * round 1: Round 1: ") and "resolved" in line for line in log)  # and after the round
    assert any(line.startswith("  done fix_round (") and "model call(s)" in line for line in log)


# One answer's usage_metadata, as LangChain reports it for Azure OpenAI.
USAGE = {"input_tokens": 1200, "output_tokens": 300, "total_tokens": 1500,
         "input_token_details": {"cache_read": 1024}, "output_token_details": {"reasoning": 250}}


def test_usage_counts_tokens_by_kind():
    assert Usage.of(USAGE) == Usage(input=1200, cached=1024, output=300, reasoning=250)
    # A priority or flex deployment prefixes the details with its tier.
    tiered = {**USAGE, "input_token_details": {"priority_cache_read": 1024, "priority": 176},
              "output_token_details": {"priority_reasoning": 250}}
    assert Usage.of(tiered) == Usage.of(USAGE)
    assert Usage.of(None) == Usage() and Usage.of({"input_tokens": 5}).cached == 0
    assert str(Usage.of(USAGE) + Usage.of(USAGE)) == "3,000 tokens: in 2,400 (cached 2,048), out 600 (reasoning 500)"


def test_the_live_log_gives_each_steps_tokens_by_kind():
    out = io.StringIO()
    log = LiveLog(stream=out)
    step = uuid4()
    log.on_chain_start({}, {}, run_id=step, metadata={"langgraph_node": "assess"}, name="assess")
    for _ in range(2):
        log.on_chat_model_start({}, [], metadata={"checkpoint_ns": "assess:1"})
        log.on_llm_end(LLMResult(generations=[[ChatGeneration(message=AIMessage(content="", usage_metadata=USAGE))]]))
    log.on_chain_end({}, run_id=step)
    done = out.getvalue().splitlines()[-1]
    assert done.startswith("  done assess (")
    assert done.endswith("s, 2 model call(s), 3,000 tokens: in 2,400 (cached 2,048), out 600 (reasoning 500))")


def test_the_live_log_counts_calls_a_step_makes_in_parallel():
    """The judge makes its calls two at a time (refine.judge): none may be lost from the count."""

    from concurrent.futures import ThreadPoolExecutor

    out = io.StringIO()
    log = LiveLog(stream=out)
    step = uuid4()
    log.on_chain_start({}, {}, run_id=step, metadata={"langgraph_node": "judge_pages"}, name="judge_pages")

    def call(_):
        log.on_chat_model_start({}, [], metadata={"checkpoint_ns": "judge_pages:1"})
        log.on_llm_end(LLMResult(generations=[[ChatGeneration(message=AIMessage(content="", usage_metadata=USAGE))]]))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(call, range(200)))
    log.on_chain_end({}, run_id=step)

    assert "200 model call(s), 300,000 tokens" in out.getvalue().splitlines()[-1]


def test_the_live_log_shows_a_call_whose_arguments_dont_parse():
    out = io.StringIO()
    message = AIMessage(content="", invalid_tool_calls=[
        {"type": "invalid_tool_call", "name": "write_visual", "args": '{"visual": ', "id": "c1", "error": "x"}])
    LiveLog(stream=out).on_llm_end(LLMResult(generations=[[ChatGeneration(message=message)]]))
    assert out.getvalue().splitlines() == ["      -> write_visual(<arguments that aren't valid JSON, 11 chars>)"]


def test_the_live_log_shows_a_model_call_that_failed():
    from langchain_core.language_models.chat_models import BaseChatModel

    class Unavailable(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "unavailable"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            raise RuntimeError("the service said: " + "no " * 200)

    out = io.StringIO()
    try:
        Unavailable().invoke("hi", config={"callbacks": [LiveLog(stream=out)]})
    except RuntimeError:
        pass
    [line] = out.getvalue().splitlines()
    assert line.startswith("    model call failed: RuntimeError: the service said: no no")
    assert len(line) <= 160


def test_the_live_log_never_breaks_a_run_on_an_unprintable_character():
    class Cp1252(io.StringIO):
        encoding = "cp1252"

    out = Cp1252()
    LiveLog(stream=out)._print("title “Executive Overview – Profitability” → ✓")
    assert out.getvalue().startswith("title ")  # printed, with what cp1252 can't show replaced


def test_phoenix_tracing_is_off_unless_asked_for(monkeypatch, tmp_path):
    monkeypatch.setenv("T2PBI_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.delenv("T2PBI_PHOENIX", raising=False)
    monkeypatch.setattr(phoenix_module, "_enabled_at", None)
    assert phoenix_module.enable_phoenix() is None


def test_phoenix_tracing_is_skipped_when_no_server_listens(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("T2PBI_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.setenv("T2PBI_PHOENIX", "true")
    monkeypatch.setenv("T2PBI_PHOENIX_ENDPOINT", "http://127.0.0.1:9")  # nothing listens there
    monkeypatch.setattr(phoenix_module, "_enabled_at", None)
    monkeypatch.setattr(phoenix_module, "_reachable", lambda _endpoint: False)

    assert phoenix_module.enable_phoenix() is None
    message = capsys.readouterr().err
    assert "no Phoenix is listening" in message or "tracing packages are missing" in message


def test_the_live_log_shows_a_pause_not_a_failure():
    """LangGraph pauses a run by raising GraphInterrupt from the pause node: the log says paused,
    with what the run cost, not FAILED (seen on Book1, 2026-12-14)."""

    import io
    from uuid import uuid4

    from langgraph.errors import GraphInterrupt
    from langgraph.types import Interrupt

    from t2pbi.observe import LiveLog

    out = io.StringIO()
    log = LiveLog(stream=out)
    run = uuid4()
    log.on_chain_start({}, {}, run_id=run, metadata={"langgraph_node": "pause"}, name="pause")
    log.on_chain_error(GraphInterrupt((Interrupt(value={"detail": "The run has spent its budget.",
                                                       "summary": "Spent 1.69 USD"}),)), run_id=run)

    assert out.getvalue().splitlines()[1:] == ["  PAUSED pause: The run has spent its budget.", "    Spent 1.69 USD"]
