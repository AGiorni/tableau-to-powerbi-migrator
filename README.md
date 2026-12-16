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
    ingest -.->|source_connections| map_model
    ingest -.->|packaged_data| unpack_extracts
    unpack_extracts --> map_model
    map_model -.->|translate| translate_expressions
    map_model -.->|nothing_to_translate| map_visuals
    translate_expressions --> validate_expressions
    validate_expressions -.->|repair| translate_expressions
    validate_expressions -.->|done| map_visuals
    validate_expressions -.->|llm_lost| stop_without_llm
    validate_expressions -.->|pause| pause
    map_visuals -.->|done| assemble
    map_visuals -.->|llm_lost| stop_without_llm
    stop_without_llm -.->|end| END
    stop_without_llm -.->|finalize| finalize_refine
    assemble -.->|validate| validate_tmdl
    assemble -.->|skip| END([end])
    validate_tmdl --> validate_pbir
    validate_pbir -.->|desktop| open_desktop
    validate_pbir -.->|skip| END
    open_desktop -.->|refine| prepare_workspace
    open_desktop -.->|done| close_desktop
    close_desktop --> write_handover
    prepare_workspace -.->|layout| fix_layout
    prepare_workspace -.->|measure| assess
    fix_layout -.->|measure| assess
    fix_layout -.->|reopen| sync_desktop
    fix_layout -.->|llm_lost| stop_without_llm
    assess --> judge_pages
    judge_pages --> reconcile
    reconcile -.->|round| plan_round
    reconcile -.->|done| finalize_refine
    reconcile -.->|llm_lost| stop_without_llm
    plan_round --> fix_round
    fix_round --> sync_desktop
    sync_desktop -.->|layout| fix_layout
    sync_desktop -.->|measure| assess
    sync_desktop -.->|lost| finalize_refine
    finalize_refine --> write_handover
    write_handover --> END
    map_visuals -.->|pause| pause
    open_desktop -.->|pause| pause
    fix_layout -.->|pause| pause
    reconcile -.->|pause| pause
    START -.->|more rounds| extend_refine
    extend_refine -.->|round| plan_round
    extend_refine -.->|done| finalize_refine
    extend_refine -.->|pause| pause
    START -.->|cut off mid-step| recover
    recover -.->|again from its start| STEP([the step it was cut off in])
    pause -.->|resume or finish| translate_expressions & map_visuals & assemble & open_desktop & close_desktop & plan_round & sync_desktop & finalize_refine
```

Dotted edges are decisions made by a router at run time. Regenerate the exact diagram from the
code with `python -c "from t2pbi.graph import build_graph; print(build_graph().get_graph().draw_mermaid())"`.

Deterministic code does parsing and generation. The LLM (Azure OpenAI) is used where the
workbook is genuinely ambiguous: calculated field → DAX translation (with a validate-and-repair
loop) and visual mapping for worksheets no rule matches. t2pbi is an agentic accelerator, so the
LLM is required: the CLI won't run without it. An unusable answer still degrades and is reported
(the calculation stays `BLANK()` with an error, the sheet is skipped with a warning), so the
project always opens. A call that gets no answer fails the same way: each attempt waits at most
2 minutes (`T2PBI_AZURE_OPENAI_TIMEOUT`), with 2 retries. But an LLM that stops answering stops
the work, loudly: the CLI checks with one test call before it starts, and after 2 calls in a row
with no answer the run **pauses**, saved, and exits 3; `t2pbi resume <out>` carries it on once the
service answers again (see "A budget, pausing and resuming" below).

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
- **Refinement** (`--refine`): after the first pass, agents fix what it got wrong, in rounds,
  checked in Power BI Desktop.
  - A layout agent makes every visual readable.
  - A visual judge compares each page with your Tableau screenshots.
  - A developer agent fixes the most severe problems on the list, and each round is a git
    commit.
  - A run can have a budget. It pauses and resumes, recovers from a crash, and a finished run can
    be given more rounds.
- **The supervisor UI** (`t2pbi ui`): a local web page to start runs and watch them (what each
  has cost, its problems and rounds, its pages beside Tableau's screenshots), then pause, stop or
  resume them.

What refinement can't see yet: behaviour (tooltips, how visuals filter each other, anything after
a click), and whether the data Power BI loads matches Tableau's. Both are in the backlog, and a
redesign of refinement, visual by visual, is under way on `feature/visual-cycle`.

Open work is in [BACKLOG.md](BACKLOG.md); the reasoning behind past decisions is in
[docs/DEVLOG.md](docs/DEVLOG.md). For a visual map of the pipeline, open
[docs/architecture.html](docs/architecture.html) in a browser.

## Try it on Book1

You need Windows and an Azure OpenAI deployment that takes tool calls and images (the
refinement agents use both). The setup script installs the rest.

```powershell
git clone https://github.com/AGiorni/tableau-to-powerbi-migrator.git
cd tableau-to-powerbi-migrator
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
```

(`-ExecutionPolicy Bypass` runs this one script without changing the machine's policy.)

The script:
1. Checks Python 3.11+, Node.js, .NET 8, git and Power BI Desktop. It offers to install what's
   missing with winget, asking first; then open a new terminal and run it again.
2. Installs t2pbi into `.venv`, Microsoft's pinned Power BI tools, the TMDL validator and the
   supervisor UI.
3. Asks for your Azure OpenAI endpoint, deployment and key (hidden as you type; leave the key
   empty to sign in with `az login`). It writes them to `.env`, which git ignores.
4. Asks whether you accept the EULA of Microsoft's Power BI Authoring MCP server, which t2pbi
   needs. It writes your acceptance only if you type `yes`.
5. Ends with `t2pbi check`, which lists everything the machine still lacks, each with how to get
   it.

Run the script again at any time: it skips what's done. `.\.venv\Scripts\t2pbi check` alone
says what's missing.

Then, once, open Power BI Desktop, sign in and close it. Start the supervisor UI:

```powershell
.\.venv\Scripts\t2pbi ui
```

In the page, choose **New migration**:
- **Tableau workbook:** `samples\Book1\Book1.twb`, a small Superstore dashboard (use Browse).
  Its data is in the repo, in `samples\Book1\data\`.
- **Screenshots folder:** `samples\Book1\screenshots`.
- **Refine:** on.
- **Budget:** 3. A budget needs the model's prices in `.env`; the script asks for them.

Expect about an hour and about $3 for five rounds of fixes. That's from Book1's runs so far;
another model may do better or worse. Power BI Desktop opens and closes by itself during the
run: leave it be.

## Install by hand

Or set up each piece yourself. `scripts\setup.ps1` does the same, plus the `extract` extra and
the supervisor UI's page:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev,ui]"
copy .env.example .env    # then fill in your settings (Azure OpenAI, the EULA)
pytest
```

The extras: `dev` (pytest, ruff), `ui` (the supervisor UI's server; its tests need it too),
`extract` (`--use-packaged-data`), `trace` (Phoenix traces).

Settings and secrets live in `.env` (gitignored); `.env.example` lists them all. Real
environment variables take precedence over the file. With Azure OpenAI configured there, one
test (`test_live_translation_smoke`) calls it on every full test run.

Required: every written project is validated and then opened in Power BI Desktop, and
`t2pbi migrate` won't start without the tools for both:
- Microsoft's pinned Power BI tools (`npm ci` in `tools/`, needs Node.js): `powerbi-report-author`
  validates the report, the Desktop Bridge opens Desktop, and the Authoring MCP server loads the
  data and checks the measures.
- The TMDL validator for the model: built with a .NET 8 or later SDK, it runs on the .NET 8
  runtime.
- Power BI Desktop on Windows, signed in once. t2pbi finds both the classic and the Microsoft
  Store install.
- Your acceptance of the Authoring MCP server's EULA
  (https://go.microsoft.com/fwlink/?LinkId=2381247): set `PBI_MODELING_MCP_ACCEPT_EULA=true` in
  `.env`. t2pbi never accepts it for you.

```powershell
cd tools; npm ci; cd ..
dotnet publish tools\tmdl-validate -c Release -o tools\tmdl-validate\bin\publish
t2pbi check    # what's still missing, all at once
```

## Running migrations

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
same live source. A data file (CSV, Excel) is read from the path the workbook saved; if it isn't
there, from beside the workbook or from a `data` folder beside it, as Tableau looks for a moved
workbook's files (Book1 reads `samples\Book1\data\` this way). A file found nowhere is a warning
in the report: the project opens without that table's rows. A packaged workbook (`.twbx`) may also carry its data as a Tableau extract;
for a preview or testing when that source can't be reached (e.g. a workbook downloaded from
Tableau Public, whose connection names a file on its author's machine), `--use-packaged-data`
unpacks each extract table to `<out>\data\*.csv` and loads those instead. That's a snapshot that
won't refresh from the source. It needs Tableau's Hyper API (`pip install -e ".[extract]"`).
`data\` is in the project's `.gitignore`: it's the workbook's data.

With `--refine` (needs Azure OpenAI, with a deployment that takes tool calls and images), a
refinement agent then fixes what the first pass got wrong, in rounds:

```powershell
t2pbi migrate .\samples\Book1\Book1.twb --out .\out --refine --reference-images .\samples\Book1\screenshots
```

0. **Make every visual readable.** Before each assessment, a layout agent looks at each page
   with screenshots that changed since it last looked (every one the first time), as Desktop
   draws it: the whole page and close-ups of its visuals, captured at twice the screen's scale
   after reloading the report. It keeps Tableau's arrangement and makes each visible visual
   readable by moving and resizing visuals and changing their formatting, never their type,
   fields or text, and never showing what Tableau hides. What it can't fix that way goes on the
   list (a one-row table that only a card would show, for the agent below). The first pass
   already gives a fixed-size dashboard's page the dashboard's own size.
1. **Assess everything into one issue list.** Every source of evidence is measured:
   - the checks derived from the workbook, and the validators;
   - the calculations the first pass left untranslated;
   - the layout checks: a visible visual off the page, of no size, too small for its type, or
     covered by another more than in Tableau's arrangement;
   - with Power BI Desktop: whether it opens the project, its model engine (broken measures, a
     refresh that fails), the visuals with no data, and a visual judge comparing each page with
     your screenshots of the Tableau sheet (`--reference-images`: one folder per sheet, named
     after it, with one or more images).

   Each problem has a level (project, model object, page, visual) and a severity: S0 doesn't
   open or validate, S1 missing or empty, S2 wrong meaning, S3 wrong behaviour or slice, S4 looks
   different. Pages without screenshots aren't compared with a picture. The small thumbnails
   Tableau stores in the workbook aren't used: too little detail to judge by. A page is judged
   on a picture of it done: its own visuals' queries finished (watched in Desktop's model engine,
   up to 3 minutes per page; after that it is captured anyway and the judge is told which visuals
   were still loading) and its map at rest. A map never holds still in the run's Desktop, so a
   page with one is captured in a second Desktop opened on that page, which takes about a minute
   more. Visuals that take 5 seconds or more to load are listed in the report with their load
   time, and given to the agent as context.
2. **Fix the most severe five, together.** The agent gets them in one conversation (plus the
   rest of the list as context) with their evidence: per page, the Tableau facts, the page as it
   is and both pictures; per measure or calculated column, its TMDL, what Tableau computes and
   the translator's rules; and what Desktop said, if it refuses the project. It plans which
   share a cause, and fixes them:
   - it edits the report's PBIR JSON files directly, as Microsoft's report-authoring tooling
     expects, looking up visual roles, formatting and literal encodings with
     `powerbi-report-author`;
   - it adds, replaces and deletes the model's measures and calculated columns, one TMDL object
     at a time.

   Every save is validated (a model save also by Desktop's engine), and the errors go back to
   it. It ends by saying, for each problem, whether it fixed it, tried, or skipped it and why.
3. **Assess everything again and revise the list.** Desktop is reopened (it never reloads a
   changed model; about a minute on Book1), the layout agent looks at the pages the round
   changed, and everything is measured again. Each problem on the
   list is checked: resolved, still open, or new (one the judge sees only now, or one the round
   broke). A problem tried twice without success, or skipped with a reason, is set aside. Then
   the next round starts, until nothing is left to work on or five rounds have run (`--rounds N`
   for another number).

- **The output folder becomes a git repository.** The first pass is the baseline commit, and
  each round is one commit, the layout agent's changes included (round 0: its layout of the first
  pass), with what it resolved and what is new (`git log`, `git diff`).
  Rounds aren't scored: each is taken to improve the project, so the run ends on the latest
  round, as long as Desktop opens it and the validators pass; otherwise on the latest one that
  does, with a commit returning to it.
- **The project is always written, unless the run pauses in the first pass.** The CLI exits
  with 1 when errors remain in it at the end: after refinement, the errors still open in the
  round the project ends on. It exits with 2 when t2pbi couldn't do its work: a required tool or
  the LLM missing, or the LLM not answering the test call before the run. It exits with 3 when
  the run paused (its budget spent, the LLM lost during the run, or a pause asked from the
  supervisor UI). That lets scripts and CI
  tell.
- **A budget, pausing and resuming.** `--budget 5` gives a run 5 (in `T2PBI_PRICE_CURRENCY`,
  USD by default) to spend on the LLM, priced per token type from `T2PBI_PRICE_*` in `.env`.
  The run is saved after every step (`<out>/.t2pbi/`). When it has spent its budget it pauses
  between steps (a round in progress finishes, then it pauses before the next round or
  translate pass) and prints what it cost, by step. An LLM that stops answering pauses it the same
  way. Then:

  ```powershell
  t2pbi resume .\out --add-budget 3   # carry on with 3 more
  t2pbi resume .\out --finish         # end now: the latest round that opens and validates
  ```

  What a run has spent, across every session, is in `<out>/.t2pbi/spend.json`.

  A run that has finished can be given more rounds: `t2pbi resume .\out --more-rounds 2` (with
  `--add-budget` if it has a budget). They count from its last round, work on the problems still
  open first and, once none is left, retry the ones set aside. To choose what they work on, add
  `--problem "<key>"` once per problem (the keys are in `problems.csv`): the rounds work on
  those only, and end once none of them is open. Close the project in Power BI
  Desktop first: the rounds open their own and change its files. Edits you made since the run
  ended are kept, committed as "Changes after round k, not the agent's".

  A run cut off in the middle of a step (a crash, a reboot, closing the terminal, Ctrl+C) resumes
  the same way: `t2pbi resume .\out`. It closes the Power BI Desktop the run left, puts the
  project's files back as the last finished step left them, and does the step that was cut off
  again (its model calls are paid twice). Ctrl+C prints that command and exits 130.
- **A project Desktop refuses is the first problem (S0).** The agent gets what Desktop said, and
  can open the project to try a fix; once it opens, the pages are measured with Desktop's
  evidence.
- **Every run that opens Desktop leaves a handover beside the project:** `handover.md`, a brief
  for the developer who finishes the work (what each page is for, the data, the model with its
  untranslated calculations, what's still open and why), and `problems.csv` / `problems.json`,
  every problem found and what became of it.

### Test runs on the local examples

```powershell
.\.venv\Scripts\python.exe scripts\run_example.py hr_attrition web_traffic
```

Each example in `samples/local/<example>/` (its workbook and `screenshots/`) is migrated with
refinement, its packaged data and its screenshots, into `out/<example>/<date>_<id>/`: the
handover and the problem ledger, `costs.md` (time per phase and per kind of work, model and tool
calls, tokens, a cost estimate when `T2PBI_PRICE_*` are set), the live log, the report, the
first-pass and refined builds (`builds/`), and the working project. Its `README.md` opens with the
LLM health: every call that failed, every attempt the client retried, and every answer a step
couldn't use, or that there were none.

### Watching a run

A migration prints a live log to the terminal (stderr) as it goes: each graph step with its time,
and inside the refinement agent each model call (against its budget), tool call and save result,
then what the assessment after the round found. `--quiet` turns it off. A step that called the
model gives its tokens by kind: input, of which read from Azure's prompt cache (billed at a
discount), and output, of which reasoning. Each round's line in the report gives them too.

```
> fix_round: round 1 (5 problem(s))
    model call 1/60
      -> list_model_fields()
      -> read_model_object(table='Orders', name='profit ratio')
      <- list_model_fields: {"Orders": {"columns": ["Row ID", "Order ID", "Order Date", "Ship Date", ...
      <- read_model_object: /// TODO: translate from Tableau calc: sum([Profit])/sum([Sales]) (+1 line(s))
    model call 2/60
    ...
  done fix_round (127.8s, 13 model call(s), 207,719 tokens: in 203,805 (cached 187,019), out 3,914 (reasoning 1,526))
> sync_desktop
  * desktop: Reopened in Power BI Desktop (pid 11460) after round 1, data loaded.
> assess
  * Tooltip: Profit Ratio by City: Judge: 8/10 against Tableau.
> reconcile
  * round 1: Round 1: 11 resolved, 0 new, 0 of its targets still open, 0 set aside; score 273 -> 32 (commit 0206a7d).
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

### The supervisor UI

A local web page to start migrations and watch them: where each run is, what it has cost against
its budget, its problems and the rounds that worked on them, the pages beside Tableau's
screenshots, and the signs that the agents are stuck. It can pause a run at its next stop point,
stop it now, resume it (with more budget, or to finish), and open a copy of the latest round in
Power BI Desktop. A finished run's page leads with what it hands over, each with its full path: the
project (open it in Desktop from there), the handover brief (shown as a page), the problem ledger
and the git history of its rounds. From there it can be given more rounds, on the problems you
tick if you choose them.

```powershell
pip install -e ".[ui]"
cd ui; npm ci; npm run build; cd ..   # the page itself, built once (needs Node.js)
t2pbi ui --runs .\out                 # opens http://127.0.0.1:8765
```

Each run is its own `t2pbi migrate` / `t2pbi resume` process, so closing the page leaves a run
going; the page only reads the run folders (`<out>/.t2pbi/`: the saved state, `events.jsonl`,
`spend.json`, `process.json`). It listens on 127.0.0.1 only. Runs started by
`scripts/run_example.py` are shown too, and resumed from the script.
