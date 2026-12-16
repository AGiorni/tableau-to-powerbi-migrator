# Working in this repo

`t2pbi` migrates Tableau workbooks (`.twb` / `.twbx`) into Power BI Projects (`.pbip`).

## Read these first

- **[docs/architecture.html](docs/architecture.html)** — open in a browser: pipeline stages, the
  worksheet → visual decision order, Tableau → Power BI mapping rules, LLM touchpoints, gotchas.
- **[docs/DEVLOG.md](docs/DEVLOG.md)** — why the code is shaped the way it is, and a reference
  table of format constraints Power BI Desktop enforces. Check it before changing anything in
  `emit/`; several of those constraints look arbitrary and are not.
- **[BACKLOG.md](BACKLOG.md)** — open work and unresolved questions.
- **[docs/usage.md](docs/usage.md)** — the user's reference: options, refinement, budgets, resuming.

## Keeping them current

- Add a **DEVLOG** entry (newest first) when a decision is made or reversed, or when a
  non-obvious constraint is discovered. Not for routine changes — commit messages cover those.
  Record the reasoning and how it was verified, not just the outcome.
- Update **BACKLOG** in the same commit as the work that opens or closes an item. Mark an item
  **(verified)** with the date when it has been confirmed against the code.
- Update **docs/architecture.html** when a change moves what it shows: a stage added or
  reordered, a visual-mapping rule, an LLM touchpoint, a gotcha fixed. Bump the commit and date in
  its footer. Its graph is drawn from the `graph-spec` JSON in the file (each node's purpose,
  reads, writes, settings, tools, routes and code); `tests/test_architecture_doc.py` fails when the
  spec no longer matches the graph or the code, so a graph change means editing the spec. The
  drawing is for reading at a glance, not an exact copy (the owner, 2026-12-16):
  - A node marked `"hidden": true` isn't drawn, nor are its routes. Its card and the tables still
    list it.
  - `shortcuts` draws one route across a hidden node; the test checks that it stands for real
    routes.
  - Keep the drawing light: leave a new node that isn't key to the flow out of it.

  Look at the rendered page after a layout change (headless Edge: `msedge --headless=new
  --screenshot`).
- The repo is public and **README.md** is its front page, for someone who has never seen it: what
  t2pbi does, its limits, how to try it. Keep it short, and its diagram to the main steps (the
  owner, 2026-12-16). A new option or behaviour goes in **docs/usage.md**.
- Propose these updates as part of the change; don't wait to be asked.

## Architecture in one line

`.twb`/`.twbx` → ingest → parse → **Tableau IR** ([ir/tableau_ir.py](src/t2pbi/ir/tableau_ir.py))
→ mapping → **Power BI IR** ([ir/powerbi_ir.py](src/t2pbi/ir/powerbi_ir.py)) → emit (TMDL + PBIR)
→ validate. Orchestrated by one LangGraph `StateGraph` in
[graph/pipeline.py](src/t2pbi/graph/pipeline.py); its topology is drawn in that file's docstring.

## The graph is the only runner

This is an agentic accelerator: validation, repair and LLM steps belong in the graph, where they
are visible, testable and checkpointable. There is exactly one way to run a migration —
`build_graph()` / `migrate()` — used by the CLI and the tests alike. Do not add a second
orchestration path.

- **New stage → new node** in [graph/nodes.py](src/t2pbi/graph/nodes.py). Nodes stay thin: they
  delegate to `ingest/`, `parse/`, `mapping/`, `validate/`, `emit/` and return a partial state
  update. They never mutate the state they were given (copy first, as `validate_expressions` does).
- **New decision, loop or gate → conditional edge** with a named route, not an `if` or retry
  loop inside a node. The DAX repair loop (`validate_expressions` → `repair` →
  `translate_expressions`) is the model to follow.
- **State vs context.** `MigrationState` ([graph/state.py](src/t2pbi/graph/state.py)) holds data
  only, so it stays serializable. Clients, flags and budgets go in `MigrationContext` and are
  read through `runtime.context`.
- **Issues** are returned as `{"issues": [...]}`; the reducer appends them. Mapping functions
  still take a `MigrationReport`; a node creates a fresh one and returns its `issues`.
- `tests/test_graph.py` pins the topology and routing — update it with any graph change.

## The supervisor UI

`t2pbi ui` ([ui/server.py](src/t2pbi/ui/server.py), FastAPI; the React page in `ui/`) starts and
watches runs; it is not a runner. It starts each run as its own `python -m t2pbi migrate|resume`
process and only reads run folders, so closing it leaves a run going.

- **What the UI shows must be written to the run folder** (`<out>/.t2pbi/`): the checkpointed
  state, `events.jsonl` (the `RunRecorder`'s live record), `spend.json`, `process.json` (the
  heartbeat). Need something new on screen? Record it there; never reach into a live process.
- **Controls are requests, read at the graph's existing gates** ([control.py](src/t2pbi/control.py)):
  `pause.request` is one more reason for the `pause` route; `stop.request` makes the run's
  heartbeat thread interrupt it as Ctrl+C would, and `recover` redoes the step on resume.
- **Display logic lives in Python** ([ui/runs.py](src/t2pbi/ui/runs.py), [ui/words.py](src/t2pbi/ui/words.py)),
  where pytest covers it; the TypeScript types in `ui/src/api.ts` mirror its views. Every graph
  node needs a plain name in `words.STEPS` (`tests/test_ui_words.py`).
- **Build the page** after changing `ui/`: `npm ci` then `npm run build` in `ui/` (type-checks,
  then writes `ui/dist/`, gitignored). `npm run dev` serves it with hot reload against a running
  `t2pbi ui`.

## Conventions

- Deterministic code parses and generates; LLMs are used **only** where the workbook is genuinely
  ambiguous. If the input already answers the question, read the input.
- The LLM is **required** (the user's decision, 2026-12-01): there is no no-LLM mode or route, the
  CLI stops without Azure OpenAI, and `MigrationContext.chat_model` has no default. An unusable
  answer still degrades and is reported (a calculation stays `BLANK()`, a sheet is skipped), never
  breaks the project. But an LLM that stops *answering* stops the work, loudly: after 2 calls in a
  row with no answer the breaker trips (`t2pbi.llm.breaker`). A run that can resume (the CLI's:
  `MigrationContext.pausable`, saved by a checkpointer) **pauses** (`pause` node, exit 3) and
  `t2pbi resume` carries it on (the user's decision, 2026-12-14); one that can't (tests, offline
  scoring) takes `llm_lost` → `stop_without_llm`, exit 2.
  Tests and offline scoring pass `t2pbi.llm.NoAnswerChat`, a stand-in that never answers (an
  empty answer, not an error), so they stay offline and repeatable; don't add a user-facing way
  around the LLM.
- A run can have a spending budget (`--budget`, priced per token type: `t2pbi.observe.budget`;
  the user's decision, 2026-12-14). Spent, it pauses between steps, never inside a round: before
  its next round or translate pass, with its cost by step; `t2pbi resume <out> --add-budget N`
  or `--finish`. A finished run can be given more rounds (`--more-rounds N`; the open problems
  first, then the ones set aside, or only those picked with `--problem KEY`: the user's
  decisions, 2026-12-15). A pause must lose nothing:
  new state goes in `MigrationState` (saved), never in a node's memory, and a node that runs again
  on resume gives the same answer before its `interrupt`.
- A run cut off mid-step (a crash, Ctrl+C) is recovered by `t2pbi resume` (`recover` node): the
  cut-off step runs again from its start, with the project's files put back to `files_at`. So a
  node that changes the project's files returns `files_at` (a commit, or `Workspace.snapshot()`),
  and a node must be safe to run again from its start.
- Unmappable input degrades with a report warning; it does not raise. A partial migration that
  opens beats a clean failure.
- The visual catalog JSON is generated, not hand-edited — refresh it with
  `scripts/refresh_visual_catalog.py`. Visual role names come from the catalog, never intuition.

## Checks

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check src tests scripts
```

Both must pass. For refactors that should not change output, don't trust the tests alone:
snapshot the output on both revisions and compare —
`python scripts/snapshot_outputs.py snap before.json` (old revision, e.g. via `git worktree`),
the same with `after.json` on the new one, then `python scripts/snapshot_outputs.py compare
before.json after.json`. It masks the random page/visual ids, so it reports only real changes.

For a change to parsing or mapping, also score the local corpus when it's there:
`python scripts/fidelity.py --local` (third-party workbooks in `samples/local/`, gitignored, so
not in every checkout). Book1 alone has hidden general bugs before; a rule must hold across
workbooks, never be fitted to one.

## Settings and secrets

Local settings (Azure OpenAI endpoint and key, `PBI_DESKTOP_PATH`, …) go in `.env` at the repo
root: gitignored, template in `.env.example` (keep the two in sync when adding a setting).
`config.load_env_file()` loads it; real environment variables always win, and an empty value
means "use the default". Never print or commit `.env` values. Tests that read settings must set
`T2PBI_ENV_FILE` to a non-existent file, or they pick up the developer's real `.env`.

## External tools

A new machine is set up with `scripts\setup.ps1` (prerequisites via winget, asking first; the
venv, tools, validator, UI and `.env`); `t2pbi check` lists everything still missing, at once.
Keep the script, `t2pbi check` and CI in step when a tool or setting is added: CI installs
through the script (`-NonInteractive`), and the script must run in Windows PowerShell 5.1.

Microsoft's Power BI tools are pinned in `tools/package.json`; install them with `npm ci` in
`tools/`. The TMDL validator is a small .NET 8 project:
`dotnet publish tools/tmdl-validate -c Release -o tools/tmdl-validate/bin/publish` (set
`DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE=1` first, or the `dotnet` CLI can hang after the build
on a background workload check). `t2pbi/toolchain.py` finds the pinned copies before anything on
PATH. The two validators (TMDL and PBIR) and Power BI Desktop are **required** (the user's
decisions, 2026-12-07): every run validates the project and proves it opens in Desktop, and the
CLI won't start without their tools and has no flag to skip them. `run_output_validation=False`
and `use_desktop=False` are for tests and offline scoring only. Every other caller treats a
missing tool as "skip this step". Tests that need a tool are
marked `@pytest.mark.external("<tool>")` and skipped without it; `T2PBI_REQUIRE_TOOLS=1` (set in
CI) makes them fail instead. **No test launches a real Desktop**: an autouse guard in
`tests/conftest.py` fails any test that reaches the Bridge; fake it with the `fake_desktop`
fixture, or pass `use_desktop=False`.

CI (`.github/workflows/ci.yml`, GitHub Actions on Windows) installs every tool and runs the
checks above. It runs only when started by hand (`gh workflow run ci.yml`, or the Actions tab):
push and pull-request triggers are off for now, so the local checks are what gate a commit; don't
wait for CI after a push. It can't run anything that needs Power
BI Desktop (screenshots, DAX on data); run those locally. Running against Power BI Desktop needs, once per
machine: Desktop signed in, and for the Store version `PBI_DESKTOP_PATH` set to `PBIDesktop.exe`
inside the Store package folder. The Authoring MCP server only starts if the operator has accepted
its EULA (`PBI_MODELING_MCP_ACCEPT_EULA=true`) — never accept it from code or an agent.

## Parked work

`refactor/source-pluggable` (Spotfire / multi-source refactor) is parked — see BACKLOG.md. Don't
merge it or port its changes unless asked.

`feature/visual-cycle` redesigns refinement visual by visual (DEVLOG 2026-12-16, "What the judge
can't see"). It is developed in parallel, in a worktree of its own. Don't start that redesign on
another branch, and don't port its changes unless asked.
