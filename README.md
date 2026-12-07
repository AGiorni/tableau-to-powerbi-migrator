# t2pbi — Tableau → Power BI migrator

[![CI](https://github.com/AGiorni/tableau-to-powerbi-migrator/actions/workflows/ci.yml/badge.svg)](https://github.com/AGiorni/tableau-to-powerbi-migrator/actions/workflows/ci.yml)

AI-assisted tool that ingests a machine-readable Tableau workbook (`.twb` / `.twbx`) and
produces a Power BI Project (`.pbip`) folder ready to open in Power BI Desktop.

## Architecture

A **LangGraph state graph** built around two **Intermediate Representations (IRs)**: the workbook
is parsed into a Tableau IR, mapped to a Power BI IR, and only then written out as TMDL + PBIR.
The graph is the only way a migration runs, from the CLI and from tests alike.

```mermaid
graph TD
    START([start]) --> ingest
    ingest --> map_model
    map_model -.->|translate| translate_expressions
    map_model -.->|nothing_to_translate| map_visuals
    translate_expressions --> validate_expressions
    validate_expressions -.->|repair| translate_expressions
    validate_expressions -.->|done| map_visuals
    map_visuals --> assemble
    assemble -.->|validate| validate_tmdl
    assemble -.->|skip| END([end])
    validate_tmdl --> validate_pbir
    validate_pbir -.->|desktop| open_desktop
    validate_pbir -.->|skip| END
    open_desktop -.->|refine| prepare_workspace
    open_desktop -.->|done| close_desktop
    close_desktop --> END
    prepare_workspace --> assess
    assess -.->|work| pick_item
    assess -.->|done| finalize_refine
    pick_item --> fix_item
    fix_item -.->|review| review_item
    fix_item -.->|sync| sync_desktop
    review_item -.->|sync| sync_desktop
    review_item -.->|reassess| assess
    review_item -.->|work| pick_item
    review_item -.->|done| finalize_refine
    sync_desktop -.->|review| review_item
    sync_desktop -.->|work| pick_item
    sync_desktop -.->|done| finalize_refine
    finalize_refine --> END
```

Dotted edges are decisions made by a router at run time. Regenerate the exact diagram from the
code with `python -c "from t2pbi.graph import build_graph; print(build_graph().get_graph().draw_mermaid())"`.

Deterministic code does parsing and generation. The LLM (Azure OpenAI) is used where the
workbook is genuinely ambiguous: calculated field → DAX translation (with a validate-and-repair
loop) and visual mapping for worksheets no rule matches. t2pbi is an agentic accelerator, so the
LLM is required: the CLI won't run without it. An unusable answer still degrades and is reported
(the calculation stays `BLANK()` with an error, the sheet is skipped with a warning), so the
project always opens.

## Status

Working end to end on the sample workbooks:

- **Data model** — tables, relationships, typed Power Query for CSV, Excel, SQL Server,
  PostgreSQL and MySQL; calculated fields translated to DAX (LLM) or flagged for review.
- **Worksheets → visuals** — shelf-aware mapping (orientation, time axis, series, small
  multiples), Measure Names/Values sheets as tables, maps, and an LLM router for ambiguous
  sheets, all checked against Power BI's visual catalog. Read from each sheet: Tableau's default
  stacking, the custom title, the Tooltip shelf, the sort, and row counts (as `COUNTROWS`
  measures). A sheet shown in another sheet's tooltip becomes a hidden report-page tooltip.
- **Dashboards → report pages** with slicers. A worksheet gets a page of its own only if Tableau
  viewers can open it as a tab: a sheet hidden in Tableau and shown on a dashboard is only a
  visual on that dashboard's page.
- **Validation** — after the build, Microsoft's own checkers read the written files: TOM's TMDL
  serializer for the model and `powerbi-report-author validate` for the report; diagnostics land
  in the migration report. Both are required, like the LLM.
- **Fidelity** — `scripts/fidelity.py` scores how faithfully the samples are migrated, against
  hand-reviewed expectations in `samples/<workbook>/expected.toml`: structure (in CI), and with
  `--render` the numbers (queried in Power BI Desktop) and the pictures (an LLM compares Desktop
  screenshots with Tableau screenshots in `samples/<workbook>/screenshots/`). The samples and
  their layout are described in [samples/README.md](samples/README.md). `--local` scores a
  corpus of your own workbooks (`samples/local/`, gitignored) on checks derived from each
  workbook, with no oracle needed.

Open work is in [BACKLOG.md](BACKLOG.md); the reasoning behind past decisions is in
[docs/DEVLOG.md](docs/DEVLOG.md). For a visual map of the pipeline, open
[docs/architecture.html](docs/architecture.html) in a browser.

## Quick start

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
copy .env.example .env    # then fill in your settings (Azure OpenAI, Power BI Desktop path)
pytest
```

Settings and secrets live in `.env` (gitignored); `.env.example` lists them all. Real
environment variables take precedence over the file.

Required: every written project is validated and then opened in Power BI Desktop, and
`t2pbi migrate` won't start without the tools for both:
- Microsoft's pinned Power BI tools (`npm ci` in `tools/`, needs Node.js): `powerbi-report-author`
  validates the report, the Desktop Bridge opens Desktop, and the Authoring MCP server loads the
  data and checks the measures.
- The TMDL validator for the model (needs a .NET 8 or later SDK).
- Power BI Desktop on Windows, signed in once. For the Microsoft Store version, set
  `PBI_DESKTOP_PATH` in `.env` to its `PBIDesktop.exe`.
- Your acceptance of the Authoring MCP server's EULA
  (https://go.microsoft.com/fwlink/?LinkId=2381247): set `PBI_MODELING_MCP_ACCEPT_EULA=true` in
  `.env`. t2pbi never accepts it for you.

```powershell
cd tools; npm ci; cd ..
dotnet publish tools\tmdl-validate -c Release -o tools\tmdl-validate\bin\publish
```

Every run proves the project opens: Desktop opens it, loads its data and has its engine check
every measure (about a minute on Book1). A project Desktop refuses is an error in the report,
with what Desktop said: its dialog's message, read from an image of it, names the objects at
fault (for example a circular dependency between two calculated columns). If Desktop can't be
used on the machine (not signed in, a hang), the project is written but reported as not
verified.

Run a migration (needs Azure OpenAI: `T2PBI_AZURE_OPENAI_*` in `.env`, see `.env.example`):

```powershell
t2pbi migrate .\samples\Book1\Book1.twb --out .\out --report .\out\report.json
```

The model keeps each workbook's own connections, so the migrated report refreshes from the
same live source. A packaged workbook (`.twbx`) may also carry its data as a Tableau extract;
for a preview or testing when that source can't be reached (e.g. a workbook downloaded from
Tableau Public, whose connection names a file on its author's machine), `--use-packaged-data`
unpacks each extract table to `<out>\data\*.csv` and loads those instead. That's a snapshot that
won't refresh from the source. It needs Tableau's Hyper API (`pip install -e ".[extract]"`).
`data\` is in the project's `.gitignore`: it's the workbook's data.

With `--refine` (needs Azure OpenAI, with a deployment that takes tool calls and images), a
refinement agent then fixes what the first pass got wrong, one page at a time:

```powershell
t2pbi migrate .\samples\Book1\Book1.twb --out .\out --refine --reference-images .\samples\Book1\screenshots
```

- The output folder becomes a git repository: the first pass is the baseline commit, and every
  change the agent makes that is kept is one more commit (`git log`, `git diff` to review it).
- The work list comes from checks derived from the workbook, validator errors, problems in the
  report and — with Power BI Desktop — what its model engine says (broken measures, visuals with
  no data) and a visual judge comparing each page with your screenshots of the Tableau sheet
  (`--reference-images`: one folder per sheet, named after it, with one or more images). Pages
  without screenshots aren't compared with a picture; Desktop is opened even without any, for
  its engine.
  The small thumbnails Tableau stores in the workbook are not used: too little detail to judge by.
  A page is screenshotted until two captures in a row agree; one that never stops changing (a
  map still drawing) isn't judged, and the judge is told what the data says about each visual.
- The agent edits the report's PBIR JSON files directly, the way Microsoft's report-authoring
  tooling expects: it reads a page or visual file, looks up visual roles, formatting properties and
  literal encodings with `powerbi-report-author`, and saves the file. Every save is validated —
  Microsoft's PBIR validator plus t2pbi's check that every field exists in the model — and the
  errors go back to the agent to repair. It also adds, replaces and deletes the model's measures
  and calculated columns, one TMDL object at a time (a dimension calculation the first pass made a
  measure becomes a column; a date level becomes a truncated-date column); each such save is
  checked by Microsoft's TMDL parser and, with Desktop, by its model engine. Desktop reloads a
  changed report but never a changed model, so after a model change it is reopened on the files
  (about a minute on Book1). A deterministic review then keeps a change only if it
  adds no validator error, no check that passed breaks, and the page improves (a check or a
  validator error fixed); otherwise it's reverted and the page gets one retry with the reasons.
- The project is always written. The CLI exits with 1 when errors remain in it at the end (after
  refinement, the validators' verdict on the final files counts), so scripts and CI can tell.
- Refinement needs Power BI Desktop's evidence. A change is kept only if Desktop still opens the
  project with it. When Desktop refuses the first pass, making it open is the agent's first work
  item: it gets what Desktop said, and can open the project to try a fix. Once it opens, the
  pages are assessed and refined as usual.

### Watching a run

A migration prints a live log to the terminal (stderr) as it goes: each graph step with its time,
and inside the refinement agent each model call (against its budget), tool call and save result,
then the review's decision. `--quiet` turns it off.

```
> fix_item: Key Performance Indicators (6 problem(s))
    model call 1/25
      -> read_visual(visual='Key Performance Indicators')
      <- read_visual: 4,531 characters
    model call 2/25
      -> write_visual(visual='Key Performance Indicators', content=<1,990 chars>)
      <- write_visual: Saved visual 'e2805c3b7e3d4e5aa089' on page 'Key Performance Indicators'. Validation: no errors.
  done fix_item (6.4s, 4 model call(s), 0 tokens)
> review_item: Key Performance Indicators
  * Key Performance Indicators: Kept as commit b42c80b: set the title
```

For the full detail (every prompt, image, answer and tool result, browsable as a tree) send the
traces to a local [Arize Phoenix](https://github.com/Arize-ai/phoenix):

```powershell
pip install -e ".[trace]"
python scripts\phoenix_server.py     # leave it running; open http://localhost:6006
# in .env: T2PBI_PHOENIX=true, then run a migration as usual
```

The launcher starts Phoenix with its usage telemetry off and listening on localhost only:
traces hold the prompts, the report JSON and the screenshots, which is client data for a
client workbook.
