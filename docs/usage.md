# Usage guide

The reference for running t2pbi. To try it first, follow "Try it on Book1" in the
[README](../README.md#try-it-on-book1).

- [Set up](#set-up)
- [Run a migration](#run-a-migration)
- [Where the data comes from](#where-the-data-comes-from)
- [Refinement](#refinement)
- [Budget, pause and resume](#budget-pause-and-resume)
- [What a run leaves behind](#what-a-run-leaves-behind)
- [The supervisor UI](#the-supervisor-ui)
- [Watch a run in detail](#watch-a-run-in-detail)
- [Run the local examples](#run-the-local-examples)

## Set up

### With the script

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
```

`-ExecutionPolicy Bypass` applies to this one script and doesn't change the machine's policy. The
script:

1. Checks for Python 3.11+, Node.js, the .NET 8 SDK, git and Power BI Desktop. It asks before
   installing a missing one with winget. Afterwards, open a new terminal and run the script again.
2. Installs t2pbi into `.venv`, then Microsoft's Power BI tools, the model validator and the
   supervisor UI.
3. Asks for your Azure OpenAI endpoint, deployment, key and prices, and writes them to `.env`, which
   git ignores. Leave the key empty to sign in with `az login`.
4. Asks whether you accept the [EULA](https://go.microsoft.com/fwlink/?LinkId=2381247) of
   Microsoft's Power BI Authoring MCP server. t2pbi uses it to load data and check DAX, and can't run
   without it.
5. Runs `t2pbi check`, which lists anything still missing and how to get it.

You can run the script again at any time: it skips what's done.

### By hand

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev,ui,extract]"

cd tools; npm ci; cd ..
$env:DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE = "1"    # without it, dotnet can hang after the build
dotnet publish tools\tmdl-validate -c Release -o tools\tmdl-validate\bin\publish
cd ui; npm ci; npm run build; cd ..

copy .env.example .env    # then fill it in
t2pbi check
```

| Extra | What it adds |
|---|---|
| `dev` | pytest and ruff |
| `ui` | the supervisor UI's server (its tests need it too) |
| `extract` | Tableau's Hyper API, for `--use-packaged-data` |
| `trace` | traces in Arize Phoenix |

### Settings

Settings live in `.env`. [`.env.example`](../.env.example) lists and explains them all. A real
environment variable takes precedence over the file.

Power BI Desktop must be installed, from the Microsoft Store or the classic installer, and signed in
once.

## Run a migration

```powershell
t2pbi migrate samples\Book1\Book1.twb --out out\book1
```

| Option | What it does |
|---|---|
| `--out DIR` | Where the project goes. Default: `out`. |
| `--report FILE` | Also writes the migration report as JSON. |
| `--refine` | Lets the agents fix what the first pass got wrong. |
| `--reference-images DIR` | Your Tableau screenshots, for `--refine`: one folder per sheet, named after it, with one or more images. |
| `--rounds N` | The most rounds of fixes. Default: 5. |
| `--budget N` | The most to spend on the LLM. |
| `--use-packaged-data` | Loads the data packed in a `.twbx` instead of the original source. |
| `--quiet` | Turns off the live log. |

Every run validates the project, then opens it in Power BI Desktop, loads its data and checks every
measure. If Desktop refuses the project, the report gives Desktop's own message. If Desktop can't be
used, for example because nobody is signed in, the project is still written and reported as not
verified.

A dashboard becomes a page, and so does any worksheet that has its own tab in Tableau. A worksheet
hidden in Tableau appears only on its dashboard's page.

| Exit code | Meaning |
|---|---|
| 0 | Finished with no errors left |
| 1 | Finished, but the project still has errors |
| 2 | Couldn't run: a tool is missing, or the LLM isn't answering |
| 3 | Paused; carry on with `t2pbi resume` |
| 130 | Stopped with Ctrl+C; carry on with `t2pbi resume` |

## Where the data comes from

The Power BI project keeps the workbook's own connections, so it refreshes from the same source.

**CSV and Excel files.** t2pbi looks for the file at the path saved in the workbook, then beside the
workbook, then in a `data` folder beside it. If it finds none, the report has a warning and that
table opens empty.

**Packaged workbooks.** A `.twbx` can carry a copy of its data. `--use-packaged-data` unpacks it to
CSV files in `<out>\data` and loads those. Use it when you can't reach the original source, as with a
workbook from Tableau Public. It's a snapshot, so it won't refresh.

## Refinement

```powershell
t2pbi migrate samples\Book1\Book1.twb --out out\book1 --refine --reference-images samples\Book1\screenshots
```

Your Azure OpenAI deployment must accept images and tool calls. Each round has three steps.

1. **Fix the layout.** An agent looks at each page as Desktop draws it. It moves, resizes and
   reformats visuals until they can be read, keeping Tableau's arrangement. It never changes a
   visual's type, fields or text.
2. **List the problems.** Everything is measured again:
   - the validators, and checks derived from the workbook;
   - calculations that weren't translated;
   - broken measures and visuals with no data, from Desktop;
   - differences from your Tableau screenshots, from an AI judge. A page without screenshots isn't
     compared.
3. **Fix the five worst.** An agent gets those five with their evidence, such as both pictures, the
   Tableau calculation and the current DAX. It edits the report and the model. Every save is
   validated, and errors go back to the agent.

| Severity | Meaning |
|---|---|
| S0 | Doesn't open or doesn't validate |
| S1 | Missing or empty |
| S2 | Means something else |
| S3 | Behaves or slices differently |
| S4 | Looks different |

A problem the agent tried twice, or skipped with a reason, is set aside. Refinement ends when nothing
is left to work on, or after the last round.

**The output folder is a git repository.** The first pass is the first commit and each round adds one,
so `git log` and `git diff` show what changed. The project ends on the latest round that validates and
opens in Desktop.

## Budget, pause and resume

`--budget` needs your model's prices, `T2PBI_PRICE_*` in `.env`. Amounts are in
`T2PBI_PRICE_CURRENCY`, which is US dollars by default.

A run is saved after every step. It pauses when:
- it has spent its budget; a round in progress finishes first, so it can go slightly over;
- the LLM stops answering;
- you ask it to, in the supervisor UI.

```powershell
t2pbi resume out\book1                    # carry on after a pause, a crash or Ctrl+C
t2pbi resume out\book1 --add-budget 3     # carry on, with 3 more to spend
t2pbi resume out\book1 --finish           # end now, on the latest good round
t2pbi resume out\book1 --more-rounds 2    # give a finished run more rounds
```

After a crash, the step that was cut off runs again from its start, and its model calls are paid for
again.

**More rounds.** They take the open problems first, then the ones set aside. To choose, add
`--problem "<key>"` once for each problem; the keys are in `problems.csv`. Close the project in Power
BI Desktop first. Edits you made since the run ended are kept, in a commit of their own.

## What a run leaves behind

| In `<out>` | What it is |
|---|---|
| `<name>.pbip` | The project. Open it in Power BI Desktop. |
| `handover.md` | Notes for the person who finishes the report: what each page is for, the data, the model, and what's still open and why. |
| `problems.csv`, `problems.json` | Every problem found, and what became of it. |
| `.t2pbi\spend.json` | What the run has cost. |

## The supervisor UI

```powershell
t2pbi ui --runs out    # opens http://127.0.0.1:8765
```

A local web page to start migrations and follow them. It shows:
- where each run is, and what it has cost against its budget;
- its problems, and the rounds that worked on them;
- its pages beside Tableau's screenshots.

From there you can pause, stop or resume a run, give a finished one more rounds, and open the project
in Power BI Desktop.

Each run is its own process, so closing the page doesn't stop it. The page is only reachable from your
own machine.

## Watch a run in detail

The terminal shows a live log: each step with its time, and each model call and tool call with its
tokens.

To browse every prompt, image and answer, send traces to a local
[Arize Phoenix](https://github.com/Arize-ai/phoenix):

```powershell
pip install -e ".[trace]"
python scripts\phoenix_server.py    # leave it running, then open http://localhost:6006
```

Set `T2PBI_PHOENIX=true` in `.env` and run a migration as usual. Traces hold your prompts, report
files and screenshots. The script keeps Phoenix on your own machine, with its usage telemetry off.

## Run the local examples

Put your own workbooks in `samples\local\<example>\`, which git ignores, each with an optional
`screenshots` folder. Then run one or more:

```powershell
python scripts\run_example.py <example> <another>
```

Each is migrated with refinement and its packaged data, into `out\<example>\<date>_<id>\`. As well as
the files above, that folder has `costs.md` (time, calls and tokens), the live log, and a copy of the
project before and after refinement.

To score how faithfully a workbook migrates, use `scripts\fidelity.py`; see
[samples/README.md](../samples/README.md).
