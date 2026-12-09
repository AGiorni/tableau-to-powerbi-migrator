"""Tests for the LLM-backed visual router (offline, using a fake chat model)."""

from __future__ import annotations

from t2pbi.ir.powerbi_ir import FieldKind, PBIFieldRef
from t2pbi.mapping.visual_decision import Ambiguity, DecisionSource, MappingDecision
from t2pbi.mapping.visual_router_llm import LLMVisualRouter


def _ambiguous_decision() -> MappingDecision:
    return MappingDecision(
        visual_type="areaChart",
        wells={
            "Category": [PBIFieldRef(entity="Orders", property="Order Date")],
            "Y": [PBIFieldRef(entity="Orders", property="Sales", kind=FieldKind.AGGREGATION, function=0)],
            "Rows": [PBIFieldRef(entity="Orders", property="Segment")],
        },
        ambiguity=Ambiguity(reasons=["trellis vs legend"], candidates=["areaChart"]),
    )


def test_llm_router_applies_chosen_roles(fake_chat):
    chat = fake_chat(
        '{"visual_type":"areaChart","roles":{"Category":["Order Date"],"Y":["Sales"],'
        '"Series":["Segment"]},"rationale":"legend","confidence":0.8}'
    )
    resolved = LLMVisualRouter(chat).resolve(_ambiguous_decision())

    assert resolved.source is DecisionSource.LLM
    assert resolved.confidence == 0.8
    assert {f.property for f in resolved.wells["Series"]} == {"Segment"}
    assert "Rows" not in resolved.wells


def test_llm_router_falls_back_on_bad_json(fake_chat):
    resolved = LLMVisualRouter(fake_chat("sorry, not JSON")).resolve(_ambiguous_decision())

    assert resolved.source is DecisionSource.DEFAULT
    assert resolved.confidence <= 0.5
    # Deterministic guess preserved.
    assert {f.property for f in resolved.wells["Rows"]} == {"Segment"}
    # ... and never silently (DEVLOG 2026-12-09): the decision says why the LLM's choice wasn't used.
    assert resolved.llm_unused.startswith("the answer wasn't the JSON asked for: 'sorry, not JSON'")


def test_llm_router_falls_back_on_provider_error(fake_chat):
    resolved = LLMVisualRouter(fake_chat(RuntimeError("provider down"))).resolve(_ambiguous_decision())

    assert resolved.source is DecisionSource.DEFAULT
    assert resolved.llm_unused == "the model call failed: RuntimeError: provider down"


def test_llm_router_rejects_answer_missing_required_role(fake_chat):
    # Drops required "Y" -> answer is worse than the guess, so we keep the deterministic one.
    chat = fake_chat('{"visual_type":"areaChart","roles":{"Category":["Order Date"]}}')
    resolved = LLMVisualRouter(chat).resolve(_ambiguous_decision())

    assert resolved.source is DecisionSource.DEFAULT
    assert "Y" in resolved.wells
    assert resolved.llm_unused == "it left 'areaChart''s required role(s) Y empty"
    unknown = LLMVisualRouter(fake_chat('{"visual_type":"sparkle","roles":{"Y":["Sales"]}}')).resolve(_ambiguous_decision())
    assert unknown.llm_unused == "it chose 'sparkle', which isn't a known visual type"


def test_the_mapper_reports_a_choice_it_couldnt_use(fake_chat, book1_twb, monkeypatch):
    """No sample sheet is ambiguous today, so one is made so: its rule's decision is marked
    ambiguous, the LLM is asked, its call fails, and the report says so for that sheet."""

    from t2pbi.ingest import load_workbook
    from t2pbi.mapping import visual_mapper
    from t2pbi.mapping.model_mapper import map_model
    from t2pbi.mapping.report import IssueSeverity, MigrationReport
    from t2pbi.parse import parse_workbook

    rules = visual_mapper._map_worksheet

    def ambiguous(ws, *args, **kwargs):
        decision = rules(ws, *args, **kwargs)
        if decision is None or ws.name != "Sales by Category":
            return decision
        return decision.model_copy(update={"ambiguity": Ambiguity(reasons=["made so"], candidates=[decision.visual_type])})

    monkeypatch.setattr(visual_mapper, "_map_worksheet", ambiguous)
    workbook = parse_workbook(load_workbook(book1_twb))
    report = MigrationReport()
    visual_mapper.map_visuals(workbook, map_model(workbook, MigrationReport()).model, report,
                              router=LLMVisualRouter(fake_chat(RuntimeError("provider down"))))

    warned = [i for i in report.issues if i.severity is IssueSeverity.WARNING and "LLM's choice" in i.message]
    assert [i.object_name for i in warned] == ["Sales by Category"]
    assert "(the model call failed: RuntimeError: provider down); the rules' choice is kept" in warned[0].message


def test_llm_router_ignores_non_ambiguous_decision(fake_chat):
    decision = MappingDecision(
        visual_type="tableEx",
        wells={"Values": [PBIFieldRef(entity="Orders", property="City")]},
    )
    resolved = LLMVisualRouter(fake_chat("{}")).resolve(decision)

    assert resolved.source is DecisionSource.RULES


def test_llm_router_resolves_unmatched_sheet_from_available_fields(fake_chat):
    decision = MappingDecision(
        visual_type="",
        ambiguity=Ambiguity(
            reasons=["no deterministic rule matched"],
            candidates=["pieChart", "tableEx"],
            available_fields=[
                PBIFieldRef(entity="Orders", property="Category"),
                PBIFieldRef(entity="Orders", property="Sales", kind=FieldKind.AGGREGATION, function=0),
            ],
        ),
    )
    chat = fake_chat(
        '{"visual_type":"pieChart","roles":{"Category":["Category"],"Y":["Sales"]},"confidence":0.7}'
    )
    resolved = LLMVisualRouter(chat).resolve(decision)

    assert resolved.source is DecisionSource.LLM
    assert resolved.visual_type == "pieChart"
    assert {f.property for f in resolved.wells["Category"]} == {"Category"}
