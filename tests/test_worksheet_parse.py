"""Tests for worksheet parsing: mark type, shelves, encodings, field references."""

from __future__ import annotations

import pytest

from t2pbi.ingest import load_workbook
from t2pbi.ir.tableau_ir import TableauRole
from t2pbi.parse import parse_workbook
from t2pbi.parse.tableau_parser import _parse_field_ref, _parse_shelf


def test_field_ref_parsing():
    ref = _parse_field_ref("[federated.abc].[sum:Sales:qk]")
    assert ref is not None
    assert ref.field == "Sales"
    assert ref.aggregation == "sum"
    assert ref.role is TableauRole.MEASURE

    dim = _parse_field_ref("[ds].[none:Category:nk]")
    assert dim is not None
    assert dim.field == "Category"
    assert dim.role is TableauRole.DIMENSION


def test_field_ref_skips_generated_and_internal():
    assert _parse_field_ref("[ds].[Latitude (generated)]") is None
    assert _parse_field_ref("[ds].[:Measure Names]") is None
    assert _parse_field_ref("[ds].[Multiple Values]") is None
    assert _parse_field_ref(None) is None


def test_shelf_splits_nested_fields():
    refs = _parse_shelf("([ds].[none:Category:nk] * [ds].[sum:Sales:qk])")
    assert [(r.field, r.aggregation) for r in refs] == [("Category", "none"), ("Sales", "sum")]


def test_worksheet_parse_book1_if_present(tmp_path):
    from pathlib import Path

    book1 = Path(__file__).resolve().parents[1] / "samples" / "Book1" / "Book1.twb"
    if not book1.exists():
        return  # sample optional

    wb = parse_workbook(load_workbook(book1))
    sheet = next(w for w in wb.worksheets if w.name == "Sales by Category")

    assert sheet.mark_class == "Area"
    row_fields = {(r.field, r.role) for r in sheet.rows}
    assert ("Category", TableauRole.DIMENSION) in row_fields
    assert ("Sales", TableauRole.MEASURE) in row_fields
    assert any(e.kind == "color" for e in sheet.encodings)
    assert any(e.kind == "tooltip" for e in sheet.encodings)


def test_calculations_typed_on_a_shelf_are_parsed_and_mapped(tmp_path):
    # Regression (hr_attrition, web_traffic, call_center: Tableau Public): a calculation typed
    # straight onto a shelf is declared only in its sheet's <datasource-dependencies>. Unparsed,
    # its sheet had "no mappable fields" and was dropped: here a KPI card.
    from t2pbi.ir.powerbi_ir import FieldKind
    from t2pbi.mapping.model_mapper import map_model
    from t2pbi.mapping.report import MigrationReport
    from t2pbi.mapping.visual_mapper import map_visuals

    def sheet(name, calc_id, caption, mark="Text"):
        return (
            f"<worksheet name='{name}'><table><view>"
            "<datasources><datasource name='ds' /></datasources>"
            "<datasource-dependencies datasource='ds'>"
            f"<column caption='{caption}' datatype='real' name='[{calc_id}]' role='measure' type='quantitative' "
            f"user:unnamed='{name}'><calculation class='tableau' formula='SUM([Sales])*100' /></column>"
            "</datasource-dependencies></view>"
            f"<panes><pane><mark class='{mark}' /><encodings><text column='[ds].[usr:{calc_id}:qk]' /></encodings>"
            "</pane></panes><rows /><cols /></table></worksheet>"
        )

    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?>"
        "<workbook xmlns:user='http://www.tableausoftware.com/xml/user'><datasources>"
        "<datasource caption='Sales' name='ds'><connection class='textscan' filename='s.csv' />"
        "<column datatype='real' name='[Sales]' role='measure' type='quantitative' /></datasource>"
        "</datasources><worksheets>"
        + sheet("KPI 1", "Calculation_1", "SUM([Sales])*100")
        + sheet("Zero A", "Calculation_2", "0")
        + sheet("Zero B", "Calculation_3", "0")  # same caption, another calculation
        + sheet("Zero A again", "Calculation_2", "0")  # the same calculation on a second sheet
        + sheet("Zero B", "Calculation_4", "0")  # a second "0" made on that same sheet
        + "</worksheets></workbook>",
        encoding="utf-8",
    )

    workbook = parse_workbook(load_workbook(twb))
    calcs = {c.name: c.display_name for c in workbook.datasources[0].calculated_fields}
    assert calcs == {"[Calculation_1]": "SUM([Sales])*100", "[Calculation_2]": "0",
                     "[Calculation_3]": "0 (Zero B)", "[Calculation_4]": "0 (Zero B) 2"}  # measures: unique

    model = map_model(workbook, MigrationReport()).model
    report = MigrationReport()
    pages = map_visuals(workbook, model, report)
    kpi = next(p for p in pages if p.display_name == "KPI 1").visuals[0]
    assert kpi.visual_type == "cardVisual"
    assert [(f.property, f.kind) for f in kpi.wells["Data"]] == [("SUM([Sales])*100", FieldKind.MEASURE)]
    assert not [i for i in report.issues if "no mappable fields" in i.message]


def test_zone_type_written_as_type_attribute(tmp_path):
    # sales_pipeline: filter cards and legends carry ``type=`` instead of ``type-v2=``; they are
    # not copies of the worksheet they name.
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><dashboards><dashboard name='D'><zones>"
        "<zone id='1' type='layout-basic' x='0' y='0' w='100' h='100'>"
        "<zone id='2' name='Pipeline' x='0' y='10' w='100' h='90' />"
        "<zone id='3' name='Pipeline' type='filter' param='[ds].[none:Region:nk]' x='0' y='0' w='50' h='10' />"
        "<zone id='4' name='Pipeline' type='color' x='50' y='0' w='50' h='10' />"
        "</zone></zones></dashboard></dashboards></workbook>",
        encoding="utf-8",
    )
    dashboard = parse_workbook(load_workbook(twb)).dashboards[0]
    assert [(z.kind, z.worksheet) for z in dashboard.zones] == [("worksheet", "Pipeline"), ("filter", "Pipeline")]
    assert dashboard.zones[1].field.field == "Region"


def test_zones_the_author_hid_are_kept_hidden(tmp_path):
    # hospitality "Overview": a hidden "#checkin by weekday" zone over the shown "trend checkin" one.
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><dashboards><dashboard name='D'><zones>"
        "<zone id='1' type-v2='layout-basic' x='0' y='0' w='100000' h='100000'>"
        "<zone id='2' name='trend' x='0' y='0' w='50000' h='50000' />"
        "<zone id='3' name='weekday' hidden-by-user='true' x='0' y='0' w='50000' h='50000' />"
        "<zone id='4' type-v2='layout-flow' hidden-by-user='true' x='50000' y='0' w='50000' h='50000'>"
        "<zone id='5' name='inside' x='50000' y='0' w='50000' h='50000' /></zone>"
        "<zone id='6' name='weekday' type-v2='color' x='90000' y='0' w='10000' h='10000' />"  # its legend
        "</zone></zones></dashboard></dashboards></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    dashboard = workbook.dashboards[0]
    assert [(z.worksheet, z.hidden) for z in dashboard.zones if z.kind == "worksheet"] == [
        ("trend", False), ("weekday", True), ("inside", True)]  # the legend zone isn't a sheet
    assert dashboard.worksheet_names == ["trend", "weekday", "inside"]

    # On the Power BI page: every visual is there (a show/hide button can bring one back), the
    # hidden ones written hidden so they don't cover the one shown.
    from t2pbi.emit.pbir_writer import build_visual_json
    from t2pbi.ir.powerbi_ir import PBIColumn, PBIDataType, PBIModel, PBITable
    from t2pbi.ir.tableau_ir import TableauWorksheet
    from t2pbi.mapping.report import MigrationReport
    from t2pbi.mapping.visual_mapper import map_visuals

    sheets = [TableauWorksheet(name=n, mark_class="Text", rows=[_parse_field_ref("[ds].[none:Region:nk]")])
              for n in ("trend", "weekday", "inside")]
    workbook = workbook.model_copy(update={"worksheets": sheets})
    model = PBIModel(name="M", tables=[PBITable(name="T", columns=[
        PBIColumn(name="Region", data_type=PBIDataType.STRING, source_column="Region")])])
    page = next(p for p in map_visuals(workbook, model, MigrationReport()) if p.display_name == "D")
    hidden = {v.source_sheet: build_visual_json(v).get("isHidden", False) for v in page.visuals}
    assert hidden == {"trend": False, "weekday": True, "inside": True}


def test_a_title_the_dashboard_hides_is_not_drawn(tmp_path):
    # sales_pipeline: the Partner/Competitor/Category strips hide their titles; drawn, the title left
    # the 100% bars too little room and Power BI showed an icon in their place.
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><dashboards><dashboard name='D'><zones>"
        "<zone id='1' type-v2='layout-basic' x='0' y='0' w='100' h='100'>"
        "<zone id='2' name='titled' x='0' y='0' w='50' h='50' />"
        "<zone id='3' name='untitled' show-title='false' x='50' y='0' w='50' h='50' />"
        "</zone></zones></dashboard></dashboards></workbook>",
        encoding="utf-8",
    )
    from t2pbi.emit.pbir_writer import build_visual_json
    from t2pbi.ir.powerbi_ir import PBIColumn, PBIDataType, PBIModel, PBITable
    from t2pbi.ir.tableau_ir import TableauWorksheet
    from t2pbi.mapping.report import MigrationReport
    from t2pbi.mapping.visual_mapper import map_visuals

    workbook = parse_workbook(load_workbook(twb))
    assert [(z.worksheet, z.show_title) for z in workbook.dashboards[0].zones] == [("titled", True), ("untitled", False)]
    sheets = [TableauWorksheet(name=n, mark_class="Bar", rows=[_parse_field_ref("[ds].[none:Region:nk]")])
              for n in ("titled", "untitled")]
    model = PBIModel(name="M", tables=[PBITable(name="T", columns=[
        PBIColumn(name="Region", data_type=PBIDataType.STRING, source_column="Region")])])
    pages = map_visuals(workbook.model_copy(update={"worksheets": sheets}), model, MigrationReport())
    page = next(p for p in pages if p.display_name == "D")
    titles = {v.source_sheet: build_visual_json(v)["visual"]["visualContainerObjects"]["title"][0]["properties"]
              for v in page.visuals}
    # The text stays, so the visual still names its sheet; Power BI draws no title (not its own either).
    assert titles["titled"]["show"]["expr"]["Literal"]["Value"] == "true"
    assert titles["untitled"]["show"]["expr"]["Literal"]["Value"] == "false"
    assert titles["untitled"]["text"]["expr"]["Literal"]["Value"] == "'untitled'"


def test_a_dashboard_shows_only_the_legends_it_has_a_zone_for(tmp_path):
    # superstore_business Sales By Product: coloured by a set, no legend on the dashboard; ours
    # showed a "False" legend. call_center keeps the legends its dashboards place.
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><dashboards><dashboard name='D'><zones>"
        "<zone id='1' type-v2='layout-basic' x='0' y='0' w='100' h='100'>"
        "<zone id='2' name='keyed' x='0' y='0' w='50' h='50' />"
        "<zone id='3' name='keyed' type-v2='color' x='0' y='50' w='50' h='10' />"
        "<zone id='4' name='bare' x='50' y='0' w='50' h='50' />"
        "</zone></zones></dashboard></dashboards></workbook>",
        encoding="utf-8",
    )
    from t2pbi.emit.pbir_writer import build_visual_json
    from t2pbi.ir.powerbi_ir import PBIColumn, PBIDataType, PBIModel, PBITable
    from t2pbi.ir.tableau_ir import TableauEncoding, TableauWorksheet
    from t2pbi.mapping.report import MigrationReport
    from t2pbi.mapping.visual_mapper import map_visuals

    workbook = parse_workbook(load_workbook(twb))
    assert workbook.dashboards[0].legend_sheets == ["keyed"]
    colour = TableauEncoding(kind="color", field=_parse_field_ref("[ds].[none:Segment:nk]"))
    sheets = [TableauWorksheet(name=n, mark_class="Bar", rows=[_parse_field_ref("[ds].[none:Region:nk]")],
                               cols=[_parse_field_ref("[ds].[sum:Sales:qk]")], encodings=[colour])
              for n in ("keyed", "bare")]
    model = PBIModel(name="M", tables=[PBITable(name="T", columns=[
        PBIColumn(name="Region", data_type=PBIDataType.STRING, source_column="Region"),
        PBIColumn(name="Segment", data_type=PBIDataType.STRING, source_column="Segment"),
        PBIColumn(name="Sales", data_type=PBIDataType.DOUBLE, source_column="Sales")])])
    pages = map_visuals(workbook.model_copy(update={"worksheets": sheets}), model, MigrationReport())
    page = next(p for p in pages if p.display_name == "D")
    legends = {v.source_sheet: build_visual_json(v)["visual"].get("objects", {}).get("legend") for v in page.visuals}
    assert "Series" in page.visuals[0].wells
    assert legends == {"keyed": None, "bare": [{"properties": {"show": {"expr": {"Literal": {"Value": "false"}}}}}]}

    # spend_analytics: Value and Reference bars side by side draw a legend naming the two measures.
    from t2pbi.ir.powerbi_ir import FieldKind, PBIFieldRef, PBIVisual

    def bars(*measures: str) -> PBIVisual:
        return PBIVisual(name="v", visual_type="clusteredBarChart", show_legend=False, wells={
            "Category": [PBIFieldRef(entity="T", property="Region")],
            "Y": [PBIFieldRef(entity="T", property=m, kind=FieldKind.MEASURE) for m in measures]})

    assert "legend" in build_visual_json(bars("Value", "Reference"))["visual"]["objects"]
    assert "objects" not in build_visual_json(bars("Value"))["visual"]


def test_a_dashboards_text_objects_become_textboxes(tmp_path):
    # hospitality: headings ("HOSPITALITY DASHBOARD"), chart titles ("% RATE TYPE") and white
    # column labels on a black band are dashboard text objects; none was migrated.
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><dashboards><dashboard name='D'>"
        "<size maxheight='850' maxwidth='1400' minheight='850' minwidth='1400' sizing-mode='fixed' /><zones>"
        "<zone id='1' type-v2='layout-basic' x='0' y='0' w='100000' h='100000'>"
        "<zone id='2' type-v2='text' x='0' y='0' w='50000' h='10000'><formatted-text>"
        "<run fontcolor='#000000' fontname='Tableau Bold' fontsize='20'>HOSPITALITY</run>"
        "<run>Æ\n</run><run fontalignment='2' italic='true' fontname='Trebuchet MS'>Jan - Oct</run>"
        "</formatted-text></zone>"
        "<zone id='3' type-v2='layout-flow' x='0' y='50000' w='100000' h='10000'>"
        "<zone id='4' type-v2='text' x='0' y='50000' w='20000' h='10000'><formatted-text>"
        "<run fontalignment='1' fontcolor='#ffffff' fontsize='10'>ID RESERVATION</run></formatted-text>"
        "<zone-style><format attr='background-color' value='#00000000' /></zone-style></zone>"
        "<zone-style><format attr='background-color' value='#000000' /></zone-style></zone>"
        "<zone id='5' type-v2='text' x='0' y='90000' w='10000' h='10000'><formatted-text><run>Æ\n</run>"
        "</formatted-text></zone>"
        "</zone></zones></dashboard></dashboards></workbook>",
        encoding="utf-8",
    )
    from t2pbi.emit.pbir_writer import build_visual_json
    from t2pbi.ir.powerbi_ir import PBIModel
    from t2pbi.mapping.report import MigrationReport
    from t2pbi.mapping.visual_mapper import map_visuals

    workbook = parse_workbook(load_workbook(twb))
    dash = workbook.dashboards[0]
    assert (dash.width, dash.height) == (1400, 850)
    texts = [z for z in dash.zones if z.kind == "text"]
    assert len(texts) == 2  # the zone holding only a line break has no text
    heading, label = texts
    assert [[r.text for r in line] for line in heading.paragraphs] == [["HOSPITALITY"], ["Jan - Oct"]]
    assert heading.paragraphs[0][0].bold and heading.paragraphs[0][0].font is None  # Tableau's own font
    assert heading.background is None
    assert label.background == "#000000"  # transparent itself: the black band behind it shows

    page = next(p for p in map_visuals(workbook, PBIModel(name="M"), MigrationReport()) if p.display_name == "D")
    boxes = [build_visual_json(v)["visual"] for v in page.visuals]
    assert [b["visualType"] for b in boxes] == ["textbox", "textbox"]
    assert all("query" not in b for b in boxes)
    paragraphs = boxes[0]["objects"]["general"][0]["properties"]["paragraphs"]
    # The page has the dashboard's own size, so text keeps Tableau's size (DEVLOG 2026-12-09).
    assert (page.width, page.height) == (1400, 850)
    assert paragraphs == [
        {"textRuns": [{"value": "HOSPITALITY", "textStyle": {
            "fontSize": "20pt", "fontWeight": "bold", "color": "#000000"}}]},
        {"textRuns": [{"value": "Jan - Oct", "textStyle": {"fontFamily": "Trebuchet MS", "fontStyle": "italic"}}],
         "horizontalTextAlignment": "right"},
    ]
    background = boxes[1]["visualContainerObjects"]["background"][0]["properties"]
    assert background["color"]["solid"]["color"]["expr"]["Literal"]["Value"] == "'#000000'"
    assert boxes[1]["objects"]["general"][0]["properties"]["paragraphs"][0]["horizontalTextAlignment"] == "center"


def test_a_parameter_in_a_text_or_title_shows_its_value(tmp_path):
    # sales_growth "2. Select <[Parameters].[Parameter 2]> below", medical "Weekly data for <start>
    # to <end>": Tableau shows the parameter's current value (its alias for a listed one).
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources>"
        "<datasource hasconnection='false' inline='true' name='Parameters' version='18.1'>"
        "<column caption='Slice By' datatype='string' name='[Parameter 2]' param-domain-type='list' "
        "role='measure' type='nominal' value='&quot;Salesperson Account&quot;' />"
        "<column caption='Start' datatype='date' name='[Parameter 3]' role='measure' type='quantitative' "
        "value='#2023-12-07#' />"
        "<column caption='Category' datatype='string' name='[Parameter 4]' param-domain-type='list' "
        "role='measure' type='nominal' value='&quot;Dairy&quot;'><aliases>"
        "<alias key='&quot;Dairy&quot;' value='Raw Material' /></aliases></column>"
        "<column caption='Opp Amount' datatype='real' name='[Parameter 5]' role='measure' type='quantitative' "
        "value='2000000.0' />"
        "</datasource></datasources>"
        "<worksheets><worksheet name='S'><layout-options><title><formatted-text>"
        "<run>Results by &lt;[Parameters].[Parameter 2]&gt; in &lt;[Parameters].[Parameter 4]&gt;</run>"
        "</formatted-text></title></layout-options><table><view><datasources /></view><panes><pane>"
        "<mark class='Automatic' /></pane></panes><rows /><cols /></table></worksheet></worksheets>"
        "<dashboards><dashboard name='D'><zones>"
        "<zone id='2' type-v2='text' x='0' y='0' w='50000' h='10000'><formatted-text>"
        "<run>Select &lt;[Parameters].[Parameter 2]&gt; from &lt;[Parameters].[Parameter 3]&gt;</run>"
        "<run>&lt;[Parameters].[Parameter 9]&gt;</run>"
        # sales_forecast, spend_analytics: the insert as three runs of its own.
        "<run>Æ\n</run><run>Deals above $&lt;</run><run bold='true'>[Parameters].[Parameter 5]</run><run>&gt;</run>"
        "</formatted-text></zone></zones></dashboard></dashboards></workbook>",
        encoding="utf-8",
    )

    workbook = parse_workbook(load_workbook(twb))

    assert workbook.worksheets[0].title == "Results by Salesperson Account in Raw Material"
    text = workbook.dashboards[0].zones[0].paragraphs
    # An unknown parameter stays as written: nothing to show for it.
    assert [r.text for r in text[0]] == ["Select Salesperson Account from 7 Dec 2023", "<[Parameters].[Parameter 9]>"]
    assert [(r.text, r.bold) for r in text[1]] == [("Deals above $", False), ("2,000,000", True)]


def test_a_zone_collapsed_by_a_sheet_swap_is_a_hidden_visual(tmp_path):
    # hr_attrition: the monthly trend fills the container; the weekly one, swapped out, is 1px wide.
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><dashboards><dashboard name='D'>"
        "<size maxheight='950' maxwidth='1450' sizing-mode='fixed' /><zones>"
        "<zone id='1' type-v2='layout-flow' x='0' y='0' w='100000' h='100000'>"
        "<zone id='2' name='monthly' x='0' y='0' w='99931' h='100000' />"
        "<zone id='3' name='weekly' x='99931' y='0' w='69' h='100000' />"
        "</zone></zones></dashboard></dashboards></workbook>",
        encoding="utf-8",
    )
    from t2pbi.ir.powerbi_ir import PBIColumn, PBIDataType, PBIModel, PBITable
    from t2pbi.ir.tableau_ir import TableauWorksheet
    from t2pbi.mapping.report import MigrationReport
    from t2pbi.mapping.visual_mapper import map_visuals

    workbook = parse_workbook(load_workbook(twb))
    sheets = [TableauWorksheet(name=n, mark_class="Bar", rows=[_parse_field_ref("[ds].[none:Region:nk]")])
              for n in ("monthly", "weekly")]
    model = PBIModel(name="M", tables=[PBITable(name="T", columns=[
        PBIColumn(name="Region", data_type=PBIDataType.STRING, source_column="Region")])])
    pages = map_visuals(workbook.model_copy(update={"worksheets": sheets}), model, MigrationReport())
    page = next(p for p in pages if p.display_name == "D")
    assert {v.source_sheet: v.hidden for v in page.visuals} == {"monthly": False, "weekly": True}


def _layout_workbook(tmp_path, size: str, zones: str):
    from t2pbi.ir.powerbi_ir import PBIColumn, PBIDataType, PBIModel, PBITable
    from t2pbi.ir.tableau_ir import TableauWorksheet
    from t2pbi.mapping.report import MigrationReport
    from t2pbi.mapping.visual_mapper import map_visuals

    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><dashboards><dashboard name='D'>"
        f"{size}<zones><zone id='1' type-v2='layout-basic' x='0' y='0' w='100000' h='100000'>{zones}"
        "</zone></zones></dashboard></dashboards></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    names = sorted({z.worksheet for z in workbook.dashboards[0].zones if z.worksheet})
    sheets = [TableauWorksheet(name=n, mark_class="Bar", rows=[_parse_field_ref("[ds].[none:Region:nk]")]) for n in names]
    model = PBIModel(name="M", tables=[PBITable(name="T", columns=[
        PBIColumn(name="Region", data_type=PBIDataType.STRING, source_column="Region")])])
    pages = map_visuals(workbook.model_copy(update={"worksheets": sheets}), model, MigrationReport())
    return next(p for p in pages if p.display_name == "D")


def test_a_fixed_size_dashboard_keeps_its_size_and_its_proportions(tmp_path):
    # hr_attrition (1450 x 950) was stretched onto 1920 x 1080, 1.32x across and 1.14x down (DEVLOG
    # 2026-12-09): its page now has its size, and a zone keeps its place and shape on it.
    page = _layout_workbook(
        tmp_path, "<size maxheight='950' maxwidth='1450' minheight='950' minwidth='1450' sizing-mode='fixed' />",
        "<zone id='2' name='a' x='10000' y='20000' w='50000' h='40000' />",
    )
    (visual,) = page.visuals
    assert (page.width, page.height) == (1450, 950)
    assert (visual.x, visual.y, visual.width, visual.height) == (145, 190, 725, 380)


def test_a_dashboard_of_automatic_size_gets_the_default_canvas(tmp_path):
    page = _layout_workbook(tmp_path, "<size sizing-mode='automatic' />",
                            "<zone id='2' name='a' x='0' y='0' w='50000' h='50000' />")
    assert (page.width, page.height) == (1920, 1080)
    assert (page.visuals[0].width, page.visuals[0].height) == (960, 540)


def test_a_range_size_takes_its_largest(tmp_path):
    # superstore_analysis: Tableau fits it between 420 x 560 and 650 x 860.
    page = _layout_workbook(tmp_path, "<size maxheight='860' maxwidth='650' minheight='560' minwidth='420' />",
                            "<zone id='2' name='a' x='0' y='0' w='100000' h='100000' />")
    assert (page.width, page.height) == (650, 860)


def test_a_sheet_parked_off_the_dashboard_is_hidden(tmp_path):
    # hr_attrition's "Avg. Satisfaction Score" at x=103310, web_traffic's viz-in-tooltip at x=100000:
    # Tableau needs them on the dashboard but doesn't show them.
    page = _layout_workbook(
        tmp_path, "<size maxheight='950' maxwidth='1450' sizing-mode='fixed' />",
        "<zone id='2' name='shown' x='0' y='0' w='50000' h='50000' />"
        "<zone id='3' name='parked' x='103310' y='19158' w='414' h='1053' />"
        "<zone id='4' name='above' x='20000' y='-5000' w='414' h='5000' />",
    )
    assert {v.source_sheet: v.hidden for v in page.visuals} == {"shown": False, "parked": True, "above": True}


def test_a_collapsed_zone_is_measured_on_tableaus_grid(tmp_path):
    # 69 grid units is 1 px at 1450 wide but under 0.5 px at 650: hidden either way; a thin bar of
    # 769 units (spend_analytics' 7 px total) stays.
    page = _layout_workbook(
        tmp_path, "<size maxheight='860' maxwidth='650' />",
        "<zone id='2' name='swapped' x='0' y='0' w='69' h='50000' />"
        "<zone id='3' name='thin' x='0' y='60000' w='50000' h='769' />",
    )
    assert {v.source_sheet: v.hidden for v in page.visuals} == {"swapped": True, "thin": False}


def test_visuals_stack_in_tableaus_zone_order(tmp_path):
    # Every visual was written with z = 0, leaving overlaps to Desktop: a later zone is drawn on top.
    page = _layout_workbook(
        tmp_path, "<size maxheight='950' maxwidth='1450' sizing-mode='fixed' />",
        "<zone id='2' name='under' x='0' y='0' w='60000' h='60000' />"
        "<zone id='3' name='over' x='40000' y='40000' w='60000' h='60000' />",
    )
    z = {v.source_sheet: v.z for v in page.visuals}
    assert z["over"] > z["under"]


def test_no_visual_draws_power_bis_automatic_subtitle():
    # call_center: the base theme shows a subtitle, and with none of its own Power BI wrote
    # "Call Center.csv (Count) by Channel" under every chart; Tableau has no subtitle.
    from t2pbi.emit.pbir_writer import build_visual_json
    from t2pbi.ir.powerbi_ir import PBIFieldRef, PBIParagraph, PBITextRun, PBIVisual

    chart = PBIVisual(name="c", visual_type="clusteredBarChart", title="Calls by Channel",
                      wells={"Category": [PBIFieldRef(entity="T", property="Channel")]})
    text = PBIVisual(name="t", visual_type="textbox", paragraphs=[PBIParagraph(runs=[PBITextRun(value="Overview")])])
    subtitle = build_visual_json(chart)["visual"]["visualContainerObjects"]["subTitle"]
    assert subtitle == [{"properties": {"show": {"expr": {"Literal": {"Value": "false"}}}}}]
    assert "subTitle" not in build_visual_json(text)["visual"]["visualContainerObjects"]


@pytest.mark.parametrize(("visual_type", "straight"), [
    ("lineChart", True), ("stackedAreaChart", True), ("lineClusteredColumnComboChart", True),
    ("clusteredBarChart", False),
])
def test_lines_are_straight_as_in_tableau(visual_type, straight):
    # superstore_business Sales Over Time, hospitality check-in trend: Tableau joins the points
    # with straight segments; the base theme smooths every line.
    from t2pbi.emit.pbir_writer import build_visual_json
    from t2pbi.ir.powerbi_ir import PBIFieldRef, PBIVisual

    visual = PBIVisual(name="v", visual_type=visual_type, wells={"Category": [PBIFieldRef(entity="T", property="Day")]})
    objects = build_visual_json(visual)["visual"].get("objects", {})
    expected = [{"properties": {"lineChartType": {"expr": {"Literal": {"Value": "'linear'"}}}}}]
    assert (objects.get("lineStyles") == expected) is straight


def test_calculations_of_two_datasources_get_distinct_names(tmp_path):
    # account_management: two datasources each with a calculation captioned "1" -> one measure name.
    twb = tmp_path / "x.twb"
    calc = ("<column caption='1' datatype='integer' name='[{id}]' role='measure' type='quantitative'>"
            "<calculation class='tableau' formula='1' /></column>")
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources>"
        f"<datasource caption='Info' name='a'>{calc.format(id='Calculation_1')}</datasource>"
        f"<datasource caption='Brown' name='b'>{calc.format(id='Calculation_2')}</datasource>"
        "</datasources></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    names = [c.display_name for ds in workbook.datasources for c in ds.calculated_fields]
    assert names == ["1", "1 (Brown)"]
    assert workbook.display_names()["Calculation_2"] == "1 (Brown)"


def test_a_calculation_named_like_a_column_of_its_datasource_is_renamed(tmp_path):
    # account_management: calculation "Ela?" beside the column "Ela?": Desktop won't open the model.
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Teal' name='a'>"
        "<column datatype='string' name='[Ela?]' role='dimension' type='nominal' />"
        "<column caption='Ela?' datatype='string' name='[Calculation_1]' role='dimension' type='nominal'>"
        "<calculation class='tableau' formula='[Ela?]' /></column></datasource></datasources></workbook>",
        encoding="utf-8",
    )
    calc = parse_workbook(load_workbook(twb)).datasources[0].calculated_fields[0]
    assert calc.display_name == "Ela? (Teal)"


@pytest.mark.parametrize(
    ("ref", "field", "aggregation", "role", "table_calc"),
    [
        ("[ds].[sum:Sales:qk]", "Sales", "sum", "measure", None),
        ("[ds].[none:Region:nk]", "Region", "none", "dimension", None),
        # An instance number: the same field placed twice (e.g. with different table calcs).
        ("[ds].[usr:Calculation_1059753339666751488:qk:7]", "Calculation_1059753339666751488", "usr", "measure", None),
        # A quick table calculation on top of the aggregation.
        ("[ds].[pcto:sum:Sales:qk]", "Sales", "sum", "measure", "pcto"),
        ("[ds].[pcdf:avg:Order Transit Time:qk:1]", "Order Transit Time", "avg", "measure", "pcdf"),
        # A visual-total variant after the field.
        ("[ds].[sum:EmployeeCount:vtmin:qk]", "EmployeeCount", "sum", "measure", None),
        # A running total, stacked under another quick calculation (sales_growth).
        ("[ds].[cum:sum:Item Amplified Booking:qk:2]", "Item Amplified Booking", "sum", "measure", "cum"),
        ("[ds].[pcdf:cum:sum:Item Amplified Booking:qk]", "Item Amplified Booking", "sum", "measure", "pcdf"),
        # A forecast value and its prediction interval (sales_forecast, superstore_analysis).
        ("[ds].[fVal:sum:Calculation_1327154559989264385:qk]", "Calculation_1327154559989264385", "sum", "measure", "fVal"),
        ("[ds].[fPIU:sum:Profit:qk]", "Profit", "sum", "measure", "fPIU"),
        # A field whose own name has a colon (Google Analytics) keeps it.
        ("[ds].[none:ga:channelGrouping:nk]", "ga:channelGrouping", "none", "dimension", None),
        ("[ds].[tmn:ga:date:qk]", "ga:date", "tmn", "measure", None),
    ],
)
def test_column_instance_forms(ref, field, aggregation, role, table_calc):
    from t2pbi.parse.tableau_parser import _parse_field_ref

    parsed = _parse_field_ref(ref)
    assert (parsed.field, parsed.aggregation, parsed.role.value, parsed.table_calc) == (field, aggregation, role, table_calc)


def test_sheets_tableau_doesnt_show_are_no_element_of_the_dashboard(tmp_path):
    """The first HR run with the layout stage: the judge called 9 swapped-out and parked sheets
    missing, S1, each, as hidden with no switch to show them. Tableau doesn't show them when the
    dashboard opens either; the toggle is a mapping gap (BACKLOG, "Sheet swaps"), not missing
    content. They are no element, and the facts name them apart."""

    from t2pbi.refine.facts import tableau_facts, zone_ids

    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><dashboards><dashboard name='D'>"
        "<size maxheight='950' maxwidth='1450' sizing-mode='fixed' /><zones>"
        "<zone id='1' type-v2='layout-basic' x='0' y='0' w='100000' h='100000'>"
        "<zone id='2' name='monthly' x='0' y='0' w='99931' h='50000' />"
        "<zone id='3' name='weekly' x='99931' y='0' w='69' h='50000' />"
        "<zone id='4' name='tooltip sheet' x='103310' y='19158' w='414' h='1053' />"
        "</zone></zones></dashboard></dashboards></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    dash = workbook.dashboards[0]

    assert [element for element, _ in zone_ids(workbook, dash)] == ["sheet 'monthly'"]
    assert [(z.collapsed, z.off_dashboard, z.shown) for z in dash.zones] == [
        (False, False, True), (True, False, False), (False, True, False)]
    facts = tableau_facts(workbook, "D")
    assert facts["shows_sheets"] == ["monthly"]
    assert facts["sheets_on_it_not_shown_when_it_opens"] == ["weekly", "tooltip sheet"]
