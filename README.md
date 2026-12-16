# t2pbi: Tableau to Power BI migrator

t2pbi turns a Tableau workbook (`.twb` or `.twbx`) into a Power BI project (`.pbip`): the data
model, the calculations in DAX, and report pages laid out like the dashboards. AI agents then
compare the result with your Tableau screenshots and fix what differs, checking their work in Power
BI Desktop.

![The top of a dashboard three times: in Tableau, in Power BI before the first round of fixes, and in Power BI after five rounds, when the map's colours and the number formats match Tableau's](docs/images/book1.png)

*The top of [Book1](samples/Book1/), the sample dashboard in this repo. These runs are from before a
fix to how dates load, so their Order Date filter shows the wrong range.*

## How it works

```mermaid
flowchart TB
    workbook([Tableau workbook]) --> first

    subgraph first [First pass]
        direction LR
        model[Build the<br>data model] --> dax[Translate<br>calculations to DAX]
        dax --> check[Check<br>the DAX]
        check -- errors --> dax
        check --> visuals[Map sheets<br>to visuals]
        visuals --> desktop[Open in Power<br>BI Desktop]
    end

    first --> rounds

    subgraph rounds [Refinement: optional, five rounds by default]
        direction LR
        layout[Fix the<br>layout] --> judge[Compare<br>with Tableau]
        judge --> fix[Fix the five<br>worst problems]
        fix -- next round --> layout
    end

    rounds --> handover([Power BI project and handover notes])

    classDef code fill:#f6f8fa,stroke:#6e7781,color:#1f2328
    classDef ai fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef frame fill:transparent,stroke:#8b949e
    class workbook,model,check,desktop,handover code
    class dax,visuals,layout,judge,fix ai
    class first,rounds frame
```

Blue steps use an LLM.

- **The first pass is mostly plain code.** It reads the workbook and writes the project by fixed
  rules. The LLM translates calculations, and chooses a visual only when no rule fits the sheet.
- **Every project is checked.** Microsoft's validators read the files, then Power BI Desktop opens
  the project, loads the data and checks every measure.
- **Refinement is optional.** Each round is a git commit, so you can see or undo what the agents
  changed.
- **You get a list of what's left.** The handover notes say what each page is for, what was fixed
  and what still needs a person.

The pipeline is one [LangGraph](https://github.com/langchain-ai/langgraph) graph. A run can have a
spending limit, and it can be paused and resumed.

## What it migrates

| Tableau | Power BI |
|---|---|
| CSV, Excel, SQL Server, PostgreSQL and MySQL connections | Power Query to the same source |
| Tables and relationships | Semantic model (TMDL) |
| Calculated fields | DAX measures and calculated columns |
| Worksheets | Tables, maps, and bar, line, area and other charts |
| Dashboards and their filters | Report pages with slicers |
| A sheet shown in a tooltip | Tooltip page |

Anything it can't migrate is left out or left blank, and listed in the report.

## Limits

This is an early project. Expect to finish the report by hand.

- **Not every difference gets fixed.** Book1's longest run, 12 rounds, ended with 14 of the 39
  problems it found still open.
- **Refinement works from pictures.** It doesn't check what happens when you click or hover, or
  compare the loaded data with Tableau's.
- **It runs on Windows only,** because it needs Power BI Desktop.
- **It needs Azure OpenAI.** Other LLM providers aren't supported yet. Your workbook's formulas
  and pictures of its pages are sent to the deployment you set up.

## Try it on Book1

You need Windows and an Azure OpenAI deployment that accepts images and tool calls.

1. Clone the repo and run the setup script. It offers to install anything missing, then asks for
   your Azure OpenAI details and whether you accept the licence of the Microsoft tool that loads
   the data.

   ```powershell
   git clone https://github.com/AGiorni/tableau-to-powerbi-migrator.git
   cd tableau-to-powerbi-migrator
   powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
   ```

2. Open Power BI Desktop once, sign in, and close it.

3. Start the web page that runs and follows migrations:

   ```powershell
   .\.venv\Scripts\t2pbi ui
   ```

4. Choose **New migration** and fill in:

   | Field | Value |
   |---|---|
   | Tableau workbook | `samples\Book1\Book1.twb` |
   | Tableau screenshots folder | `samples\Book1\screenshots` |
   | Refine | on |
   | Budget (USD) | `3` (needs your model's prices, which setup asks for) |

Five rounds have taken about an hour and cost about $3. Power BI Desktop opens and closes by itself
during the run, so leave it alone until the run ends.

If something doesn't work, `.\.venv\Scripts\t2pbi check` lists what's missing and how to get it.

## Use it from the command line

```powershell
.\.venv\Scripts\Activate.ps1

# First pass only
t2pbi migrate sales.twbx --out out\sales

# With refinement: screenshots in one folder per sheet, and at most $5
t2pbi migrate sales.twbx --out out\sales --refine --reference-images screenshots --budget 5

# Carry on a run that paused or was cut off
t2pbi resume out\sales --add-budget 3
```

The [usage guide](docs/usage.md) covers every option, how refinement decides what to fix, and what
a run leaves behind.

## Documentation

- [Usage guide](docs/usage.md): setup by hand, options, budgets, resuming, exit codes.
- [Samples](samples/README.md): the example workbooks and how to add one.
- [Architecture](docs/architecture.html): an interactive map of the pipeline. Open it in a browser
  from your clone.
- [Development log](docs/DEVLOG.md): why the code is the way it is.
- [Backlog](BACKLOG.md): open work and known problems.

## Development

```powershell
.\.venv\Scripts\python -m pytest -q
.\.venv\Scripts\python -m ruff check src tests scripts
```

With Azure OpenAI set up in `.env`, one test makes a real call to it.
