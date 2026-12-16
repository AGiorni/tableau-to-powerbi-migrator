# Backlog

Open work and unresolved questions. Rationale for how things got this way lives in
[docs/DEVLOG.md](docs/DEVLOG.md).

Items marked **(verified)** were confirmed against the code at the date shown; the rest are
judgement calls. Remove an item when it ships, and add a DEVLOG entry if closing it involved a
decision worth remembering.

## Roadmap: agentic refinement (decided 2026-11-25)

Deterministic first pass, then an agentic refinement stage; see the DEVLOG entries of 2026-11-25.
Decided for this roadmap: Azure OpenAI as the LLM, Book1 as the only data-backed workbook for
now, GitHub Actions for CI, and an agent that edits PBIR/TMDL files directly. In order:

0. [x] **Pinned toolchain and feasibility spikes** *(done 2026-11-25)*. All four spikes passed:
   unattended rendering (after one-time machine setup), data refresh through the Authoring MCP
   server, DAX validation by the engine, and Python/LangGraph driving the server. Details in
   DEVLOG.
1. [ ] **Fidelity harness.** For each sample: Tableau visuals (the user's screenshots) and data, the Power BI output rendered through the Desktop Bridge (page PNGs)
   and queried with DAX through the Authoring MCP server, and a fidelity score. Comes first:
   without a measurement we can't tell whether the agent helps.
   - [x] *1a. Structural* *(done 2026-11-25)*: `src/t2pbi/fidelity/`, `samples/Book1/expected.toml`,
     `scripts/fidelity.py`, ratchet test; checked against the user's Tableau screenshots in
     `samples/Book1/screenshots/`. Baseline: Book1 **45/62 (73%)**, all 17 failures known gaps.
   - [x] *1b. Numeric* *(done 2026-11-26)*: `scripts/fidelity.py --render`, values queried in
     Desktop through the Authoring MCP server against the KPI screenshot's numbers. Book1: 4/9
     without the LLM, 7/9 with it.
   - [x] *1c. Visual* *(done 2026-11-26)*: Desktop screenshots against the user's Tableau
     screenshots, judged by the model on a fixed rubric. Book1: 3.2/10 without the LLM, 4.3/10
     with it. Advisory only (see DEVLOG). The app option `t2pbi migrate --reference-images
     <folder>` came with 4.4. Embedded thumbnails are no longer a fallback (2026-11-27): a sheet
     without a user screenshot isn't judged.
2. [x] **`validate_tmdl` node** *(done 2026-11-25)*. `tools/tmdl-validate` (.NET 8, TOM
   `TmdlSerializer`) prints JSON diagnostics; `validate/tmdl_cli.py` wraps it; the graph runs
   `assemble → validate_tmdl → validate_pbir`, each skipped with an INFO issue when its tool is
   missing. All three samples load cleanly.
3. [x] **Run both validators over every sample in the tests, in CI** *(done 2026-11-25; first
   CI run green the same day: 101 passed in under two minutes)*. `tests/test_output_validation.py` migrates every sample through the
   graph with both validators on; `.github/workflows/ci.yml` installs all tools on a Windows
   runner and runs ruff + pytest with `T2PBI_REQUIRE_TOOLS=1`, plus the fidelity score in the job
   summary.
4. [ ] **Agentic refinement subgraph** — in five increments (decisions in DEVLOG 2026-11-26):
   - [x] *4.1 Derived expectations* *(done 2026-11-26)*: parser reads titles, viz-in-tooltip
     links and sorts; `fidelity/derived.py` builds coverage checks from any workbook; `sort`
     structural check. Book1 baseline now 45/63.
   - [x] *4.2 Work list and workspace* *(done 2026-11-26)*: `refine/worklist.py` (one item per
     page from derived checks, report issues and, later, the judge), `refine/workspace.py` (git
     repo in the output folder, project files only), `prepare_workspace` → `assess` nodes,
     `t2pbi migrate --refine`. Book1: 15 problems on 4 pages.
   - [x] *4.3 Edit tools* *(done 2026-11-26)*: `refine/edits.py` — describe a page, list model
     fields, set visual type, bind / remove a field, set title, set sort, make a tooltip page and
     link it from its host visual. Checked against the catalog and the model; the edited Book1
     report passes both validators. Committing or reverting is the review step's job (4.4).
     *(Replaced in 4.4b by direct JSON edits; `refine/edits.py` is gone.)*
   - [x] *4.4 Agent loop* *(done 2026-11-26)*: `open_desktop` → `assess` (with the visual
     judge) → `pick_item` → `fix_item` (agent, `create_agent`) → `review_item` (commit, or
     revert + one retry) → `finalize_refine`; `--reference-images`, `--no-desktop`. Book1
     before/after in DEVLOG.
   - [x] *4.4b Direct PBIR edits* *(done 2026-11-27)*: the agent reads and writes the report's
     `page.json` / `visual.json` files whole (`refine/report_files.py`), looks things up with
     Microsoft's `powerbi-report-author` (catalog, formatting, literals), and every save is
     validated, the errors going back to it. New `validate/report_refs.py`: every field the
     report uses must exist in the model, and unknown or retiring visual types are errors (the
     PBIR validator checks neither); it runs in `validate_pbir` too. The typed edits are gone.
   - [x] *4.5 Model-side tools* *(done 2026-12-01, branch `refine/agent`)*: the agent adds,
     replaces and deletes measures and calculated columns one TMDL object at a time
     (`refine/model_files.py`); each save is checked by the TMDL validator, the reference check
     and, with Desktop open, the model engine (`validate/model_engine.py`). Desktop never reloads
     a model, so `sync_desktop` reopens it after a model change and after its revert. Desktop now
     opens without screenshots too (DEVLOG 2026-12-01).
     Left from 4.5:
     - Model errors (TMDL, broken measures) are gated but not on the work list: a work item is a
       page, and they belong to none. A `(model)` item, or attaching each to the pages that use
       the object, would let the agent fix the first pass's broken measures.
     - The engine checks a changed calculated column under a stand-in name, so another change in
       the same turn that uses it sees its old version (the refresh in `sync_desktop` still
       catches a broken result).
     - Data columns, relationships, tables (a date table) and partitions stay out of the agent's
       reach; widen only when a real gap needs one.
   - [x] *4.6 A project that doesn't open in Desktop* *(done 2026-12-07)* (from the architecture
     review; plan and decisions in DEVLOG 2026-12-07):
     - [x] *Phase 1, every run proves the project opens* *(done 2026-12-07)*. Implemented:
       - `open_desktop` runs in the first pass;
       - a refusal is an ERROR with Desktop's own message, read from its dialog;
       - an unusable Desktop leaves the project "not verified";
       - Desktop's tools are required, and `--no-desktop` and checks-only are gone.

       Verified with the real Desktop: Book1 opens, and Book1 with a cycle is refused with the
       culprits named.
     - [x] *Phase 2, the gate protects opening* *(done 2026-12-07)*: a change Desktop refuses (at
       `sync_desktop`, including after a failed reload) fails `(project)::opens in Desktop` and is
       reverted. A review never decides without a Desktop given the current files. Desktop lost
       on the last kept files stops refinement there.
     - [x] *Phase 3, a refused project is the agent's first work item* *(done 2026-12-07)*: a
       `project` item with Desktop's message, the TMDL it names and the dialog image; an
       `open_in_desktop` tool to test a fix; `assess` again once it opens.
     Phase 2's per-change gate and phase 3's project item were replaced by 4.7's rounds the same
     day: a refused project is now the S0 problem of round 1.
   - [x] *4.7 Refinement in rounds* *(done 2026-12-07; the owner's design, DEVLOG 2026-12-07)*.
     Replaces the per-item loop and its per-change gate:
     - one issue list from every assessment, by level and severity (`refine/problems.py`);
     - the most severe five fixed together in one agent conversation;
     - Desktop reopened, everything assessed again, the whole list reconciled;
     - one commit per round; a regression is a new problem; the run ends on the best round
       Desktop opened.

     It covers four items from the architecture review:
     - model problems reach the agent (untranslated calculations and broken measures, one per
       object);
     - "fixed" is measured for them (real DAX, accepted by the engine);
     - the list is revised after every round;
     - Desktop reopens once per round, not per change.

     Found by the first real runs (DEVLOG 2026-12-07), for the owner to decide:
     - [x] **Ties and hidden regressions.** *(closed 2026-12-09: rounds aren't scored or compared
       any more; DEVLOG "Rounds aren't scored")* Two rounds tied at the same score, and "ties go to
       the later round" ended Book1 on the round where the agent had broken the map. The judge's
       findings are now per element, so such a regression shows as a new problem in the report.
     - [x] **Tokens: measured, and the wasted calls removed** *(done 2026-12-07; DEVLOG
       "Refinement's cost")*.
       - Each step's and each round's tokens by kind (input, cached, output, reasoning) are in the
         live log and the report.
       - Saves are JSON objects, an unparsable call is answered with where it breaks, tools
         refuse undeclared arguments, and npm CLIs run without `cmd`.
       - About 90% of a round's input is read from Azure's cache.
     - [ ] **Trim the conversation, or a token budget per round.** For the owner to decide from the
       numbers above. A trim changes the prompt from that point, so cached reads become full-price
       input.
     - [x] **The dashboard is rarely judged.** *(resolved 2026-12-08, DEVLOG; verified 2026-12-08: judged in both assessments of a real run)* Book1's dashboard
       (Azure map) was judged in 3 of its 10 assessments in the cost runs: "the page never stopped
       changing". Each Bridge capture loads the page afresh, so the map pans again every time.
       - A page that won't hold still is now captured in a second Desktop opened on it.
       - Captures also wait for the engine to finish the page's queries.
       - A page that can't be judged is unmeasured: its problems are carried over, not found
         again.
     - [ ] **A dashboard's judge findings are coarse.** "chart_type" on a dashboard covers every
       visual on it, so fixing one of three counts as nothing. Judging per visual on dashboards
       would measure partial progress. *Addressed 2026-12-09 (DEVLOG "The visual judge reviews
       each element"): findings are keyed per element (a dashboard's sheets, filter cards, text
       objects). To close once a real run shows partial progress measured on a dashboard.*
     - [x] **Rounds aren't compared on the same list.** *(seen and closed 2026-12-09; DEVLOG "The
       visual judge reviews each element" and "Rounds aren't scored")* Each look at a page adds
       findings the judge didn't make before, mostly on elements the round didn't touch (3 looks
       at one capture: 4 of 11 keys in all), so both Book1 runs ended on round 0. The owner's
       decision: no score, 5 rounds, the project ends on the latest build that opens and
       validates; one judge look per page.
     - [ ] **A round that makes things worse is kept.** *(2026-12-09)* With no score, the project
       ends on the latest round that opens and validates, on the assumption that each round
       improves it. A round that breaks a page in a way that still opens and validates (fields
       dropped, a chart type changed) shows only as new problems in the report. Watch for it in
       the corpus runs.
     - [ ] **Found by the first GPT-astra runs** *(2026-12-09, DEVLOG "Organised test runs")*,
       for the owner to decide:
       - The budget limits a run: 5 rounds of 5 problems reach at most 25 of 97 (HR attrition)
         and 188 (web traffic) problems; the agent resolved 19 of its 22 and 13 of its 16 targets.
       - 429s from the deployment's token rate limit: 2 failed calls (two agent rounds cut short)
         and 73 retried attempts over the two runs. Raise the deployment's quota, or retry a 429
         longer than other failures.
       - The judge can't see interactions (links, tooltips): a fix to one is never confirmed.
       - Layout: visuals too small to draw (28 px tables) judged "missing"; visuals Tableau swaps
         with toggles mapped 0–1 px wide. *Addressed 2026-12-09 (DEVLOG "A layout stage"): the
         layout stage (`fix_layout`), the layout checks, the first pass at the dashboard's own
         size, and the judge's "missing" kept for what isn't there. To close once real runs on HR
         attrition and web traffic show it.* The 0–1 px visuals were already hidden, as Tableau
         shows them; the toggle itself is a mapping gap (below, "Sheet swaps").
     - [ ] **Cost** *(2026-12-10, DEVLOG "What Azure bills and caches")*:
       - Verify on the next run (GPT-sol):
         - the translator's cached share (0 % before the fix);
         - the judge's cached tokens on a repeat look at a page;
         - that sol takes tools with a reasoning effort and reads images.
       - A smaller model for the translator's first attempt, the main model for its repairs:
         measure on the corpus (`scripts/fidelity.py --local` with the LLM) before deciding.
       - Reasoning effort per step (the judge and the translator at medium), and the layout
         stage's budget (about 15 calls, only pages whose checks fail). *Sol's prices are in `.env`
         since 2026-12-14.*
     - [ ] **A spending budget; runs that pause and resume** *(2026-12-14, DEVLOG)*. Built, and
       tested offline. *Verified on Book1 with sol on 2026-12-14 (DEVLOG "Verified on Book1"):
       a crash mid-round recovered, a budget pause at $1.69 of $1.00 (one round's overshoot), a
       finish.* Left from that run:
       - A resumed run's README reports only its last session's LLM health and time; it should add
         up every session, as its spending line does.
       - `PBI_DESKTOP_PATH` goes stale when the Store updates Desktop. t2pbi falls back to the
         Store install, and to opening the project by its file association when Desktop refuses to
         be started by path. Consider dropping the setting for the Store install. To verify on sol: `scripts/run_example.py hr_attrition --budget 2`, then
       `--resume <run> --add-budget 2` from a new terminal, with `spend.json` against Azure's meters.
       Crash recovery built too (DEVLOG "Crash recovery"); to verify the same way: Ctrl+C during a
       round, then `--resume <run>` from a new terminal, and once after a reboot.
       Later:
       - ~~the supervisor UI, in its own plan~~: iteration 1 built 2026-12-15 (the item below);
       - a round cut short by the budget, ending at the agent's next model call rather than at
         the round's end;
       - ~~a stop the user asks for~~: done 2026-12-15. The UI's "Pause at the next stop point"
         goes through the pause point (`pause.request`, reason `asked`), and its "Stop now" ends
         the process the way Ctrl+C does (DEVLOG "A supervisor UI");
       - edits made while paused, committed as a "human" round. (Edits made after a run
         finished are, since 2026-12-15, when it is given more rounds.)
       - `test_live_translation_smoke` calls Azure in every full test run when `.env` configures
         it; make it opt-in.
     - [ ] **The supervisor UI** *(2026-12-15, DEVLOG "A supervisor UI")*. Iteration 1 is
       built and tested offline: `t2pbi ui`, the monitor (runs, a run, a page per round) and the
       controls (start, pause at the next stop point, stop now, resume with more budget or to
       finish, open a copy in Desktop). A finished run leads with its hand-off (2026-12-15,
       DEVLOG "What a finished run hands over"): the project, the handover (shown as a page in a
       Handover tab), the ledger and the history, each with its full path and a button to open it.
       Since 2026-12-16 (DEVLOG "The UI's banners"), a banner appears only while its problems are
       open, one per kind, and a click lists those problems. A severity legend explains S0–S4, and
       every S badge explains itself on hover.
       Left:
       - Verify on a real run. 2026-12-15: the owner ran Book1 from the form ($2.93 of a $3
         budget, 5 rounds); it paused once at their request and was resumed to the end. Still
         to check: stop during a round, then resume; close and reopen the UI while a run is
         going; open a copy; the hand-off's buttons (open the project, show in folder, open the
         ledger).
       - **Steering, parked** for a session of its own (the owner, 2026-12-15). Every input
         enters at the pause node, and what it adds goes into the saved state:
         - a note for the agent's next round ("fix the tooltip page first");
         - problem edits: park or unpark one, change its severity, add one of your own;
         - ~~"N more rounds"~~: done 2026-12-15 for a finished run (`resume --more-rounds N`, the
           hand-off panel's "More rounds" box; DEVLOG "More rounds for a finished run"). The
           open problems go first, then the ones set aside. Edits made after the run ended are
           committed before its rounds. The user can pick the problems they work on (`--problem
           KEY`, the box's checklist): those only, until none is open (2026-12-15).
           *(verified 2026-12-16)* On Book1's run of 2026-12-15 the owner started 2 more rounds
           from the box, on 1 picked problem: the run's `process.json` holds the launcher's
           `--problem=KEY` arguments, and rounds 11 and 12 took on that problem alone. A paused run
           still can't be given rounds past its limit;
         - finish now;
         - your own edits in Desktop, committed as a "human" round (above);
         - going back to round k.
       - The full setup wizard (the item "A setup wizard for a new migration" below); the form
         only lists the pages and flags missing screenshots.
       - Parallel runs: each is already its own process; what's missing is the UI showing several
         live at once, and Desktop instances that don't clash.
       - Stuck signals as Windows notifications; today they are badges on the run's page.
       - A workspace in a deep folder fails at `git add` with "Filename too long" (Windows'
         260-character limit, met by the offline tests in a long temp folder). Setting
         `core.longpaths` in the workspace repository would avoid it.
     - [ ] **The layout stage's follow-ups** *(2026-12-09, DEVLOG "A layout stage")*:
       - A model change alone doesn't send a page back to the layout stage (only its own files
         do): a measure that starts returning data can make a visual's labels too long. Narrow it
         with `pages_using` over the objects the round changed, rather than every page.
       - A fixed-size page much taller than wide (sales_forecast, 1265 × 1593) is shown fit to the
         window, small; Tableau scrolls it. `FitToWidth` would read better.
       - Text overflow in a textbox is left to the looks; no check estimates it.
     - [ ] **The judge's follow-ups** *(2026-12-09, deferred from the per-element judge; DEVLOG)*:
       - Crops of each visual, cut from the capture by its PBIR position, so small text and
         overlaps are seen at full resolution. Measured on Book1: the capture is Desktop's canvas
         (1517×922 with its Filters pane, about 200 px, on the right); a FitToPage 1920×1080 page
         is drawn at (0, 91)–(1316, 831), one scale of 0.685; an ActualSize page is centred at 1.0.
       - Whether the Bridge's `--scale 2` renders sharper text, or only scales the bitmap.
         *Answered 2026-12-09: sharper (a capture of twice the pixels, the same window; text in a
         crop reads clearly), in the same time. The layout agent's looks use it, with crops
         (`desktop/look.py`); the judge still gets the scale-1 page.*
       - One judge: `scripts/fidelity.py` still scores the corpus with `fidelity.visual.judge_sheet`,
         the old rubric judge.
       - Measure what a judgement costs and takes on the corpus's large dashboards (9–29 visuals),
         against the model's 120 s time limit per attempt.
     - [ ] **The judge can't settle what it can't see** *(2026-12-16, DEVLOG "What the judge can't
       see"; verified on Book1's run `2026-12-15_1121`)*. It compares still pictures and the page's
       files, so whatever shows only on a hover, a click or a selection is beyond it, and its
       answers clutter the agent's list:
       - **Fixes it can't confirm end up set aside as real problems.** Book1's map colour and
         fields (S2) were fixed.
         - The map's fill and the legend card share their scale measures. Checked with DAX: no
           filter, Region = West, Category = Technology.
         - The map's tooltip is the "Tooltip: Profit Ratio by City" page (`visualTooltip`).
         - The judge kept answering "does not establish that it updates", at 8 looks.
       - **A real problem it misses.** Clicking a state on Book1's map filters the legend card,
         which isn't in the map's `visualInteractions`. The card then reads "-0.1512 to 0.0000"
         for Texas while the map keeps its full scale. Checked with DAX under the state's filter,
         not by clicking. A NoFilter interaction from the map to the card would fix it.
       - **"Still" is the default, and silence resolves.**
         - 138 of 157 earlier findings were answered "still" (88%).
         - A finding it doesn't mention is carried over. A finding it doesn't repeat is resolved,
           then "comes back": 8 did.
         - The KPI title came back in rounds 7 and 10. Its claim is about a title that follows the
           selection, which no still picture settles.
       - **The rounds paid for it.** 15 of 48 targets were resolved in the round that took them
         on; rounds 1, 2 and 5 resolved none of their 5. The agents were 86% of the $5.71 spent,
         the judge 14%.
       - **Proposed, not decided:**
         1. "Can't tell" as a verdict, not a problem: a "check in Desktop" list, with what to
            click and what to expect.
         2. Code checks for behaviour: a tooltip page bound, a legend and its colours sharing
            measures, interactions, a measure evaluated under a filter (DAX).
         3. Split the judge. Discovery proposes, limited to what a round changed. A verifier
            decides, per element, on crops of both sides, with a "done when" per finding and the
            evidence cited either way.
         4. Use the user's per-sheet Tableau screenshots as the Tableau side of each element.
            Today they are dropped for sheets without a page of their own (`nodes._screenshots`).
       - **Under way:** the owner's redesign of refinement visual by visual: compare one visual,
         fix it, check it, then the next. It lives on branch `feature/visual-cycle` (2026-12-16).
     Left from the review:
     - [x] A checkpointer, so a long run can resume (state is serializable; Desktop's pid isn't
       resumable, so a resumed run reopens it). *(Done 2026-12-14: `graph/checkpoint.py`, the
       `pause` node, `t2pbi resume`; DEVLOG "A spending budget per run". A pause comes from the
       budget, a lost LLM, or since 2026-12-15 the user asking for one in the supervisor UI.)*
     - [ ] The derived checks lag the mapper, and they now rank problems: a check wrong about the
       migration sends the agent after a non-problem (see "The scorer lags the mapper").
       *2026-12-15: one case fixed. The title check read a title bound to a measure as no title,
       and Book1's round 10 undid round 8's faithful titles to please it (DEVLOG "One problem,
       one row").*
     - [ ] The first pass drops the fields Tableau inserts into a title (`Sales by Category
       <State/Province>`: `title_fields`). It could emit them as a measure (the selection, or
       "All"), as Book1's agent did in round 8. Then the title check could require the dynamic part;
       today a fixed title passes, and only the judge flags it. *(2026-12-15)*
     - [ ] Two more proposals from the Book1 diagnosis, not taken (the owner chose the title check
       and the layout agent's keys, 2026-12-15):
       - the round lines count a problem that came back as new ("7 new" was 2 new and 5 came
         back): show them apart;
       - a problem that comes back restarts at 0 attempts, even one set aside before it was
         resolved, so one the judge keeps dropping and finding again is never set aside for good.
         Keeping its attempts would change how the queue behaves: the owner's call.
     - [ ] Report the agent's kept fixes by kind across runs, so repeated ones become first-pass
       work (the corpus loop).
     - [ ] A round's model changes are only engine-checked at save (DEFINE). Running the
       first-pass translator's offline rules (`expression_translator.check_dax`: cycles,
       reserved names) at save would catch a refusal before Desktop does.

   Original description: A tool-using agent inside the graph that works through
   report issues and fidelity gaps on the baseline `.pbip`. Tools: edit PBIR/TMDL files, the
   Authoring MCP server, `powerbi-report-author validate`, Desktop Bridge reload and screenshot,
   the user's Tableau screenshots. Keeps a change only if it validates and fidelity doesn't drop; one git
   commit per change; bounded by a budget.

Supporting work, to be designed with step 4: a structured `diagnostics` field in the state (the
agent's work list, separate from the report's `issues`); the output project as a git repository
(baseline commit, one commit per accepted change), so a failed run never leaves a half-broken
project; and a baseline normalized through Microsoft's TMDL serializer, so the first model edit
doesn't diff every file.

- [ ] **Shared traces for a team.** *(raised 2026-11-27)* Phoenix runs per developer, on
  localhost (DEVLOG 2026-11-27). If several people need to see the same runs, a Langfuse
  instance self-hosted on a company server is the next step: it takes the same OpenTelemetry
  spans. Decide where it runs and who may see client traces first.

- [ ] **Use the engine's DAX validation in the repair loop.** When the Authoring MCP server and a
  Desktop instance are available, `dax_query_operations Validate` catches unknown columns and
  real syntax errors that `validate/dax.py`'s bracket check misses; feed its message back to the
  LLM on the `repair` route, keeping the bracket check as the offline fallback.
  *(2026-12-01)* `validate/model_engine.check_definitions` now does this for the refinement agent
  (measures and columns defined in the query itself, so the model needn't contain them); the
  first pass would need a Desktop opened before `assemble`, which it doesn't have.
- [ ] **A page screenshot can fail right after a reload.** *(seen 2026-11-26)* Once, on
  "profit ratio by geography" after the agent made it a filled map: `BRIDGE_ERROR: Report canvas
  capture metadata is not ready` (clip height 0), even with the CLI's own 120 s retry budget. The
  review then had no picture and, the item being judge-only, refused the change — safe, but a
  possibly good change was lost. Find out whether filled maps render at all in this Desktop
  (map visuals can be disabled in Options › Security) before adding a retry.
  *(seen again 2026-11-30; resolved the same day, DEVLOG)* Book1's map page came out with no tiles
  in one Desktop and tiles but no data marks in the other. The marks were missing because the map's
  measure was an untranslated `BLANK()`; the tiles, because the map was still drawing. Pages are
  now captured until two shots agree (`desktop.capture`), and the judge and the review are told
  which visuals have no data (`fidelity.data`).

- [ ] **Desktop can hang on "loading project" during a reload.** *(seen once, 2026-12-01)* Right
  after `sync_desktop` reopened it, with another session's Desktop rendering at the same time.
  Not reproduced on the same project alone. Runs now survive it (the call times out and Desktop
  is reopened, DEVLOG 2026-12-01); if it recurs, note what else was running, and whether two
  Desktops loading at once is the trigger.
- [x] **Pages with a map are never judged.** *(seen 2026-11-30; resolved 2026-12-08, DEVLOG; verified 2026-12-08 with a real Desktop: the dashboard settled in a Desktop opened on it)*
  With data, an Azure Map never settled: 28 % of the map page's pixels were still changing after
  5 captures. The cause was the Bridge: each capture switches to the page and loads it again. A
  page that won't hold still is now captured in a Desktop opened on it (the owner's choice over
  judging around the moving visual).
- [x] **A capture's engine wait is engine-wide.** *(seen and resolved 2026-12-08, DEVLOG)* The
  first design waited while *any* report query ran, so a page could wait for another page's
  leftover query. Now a page waits only for queries that name its own visuals' fields, at most 3
  minutes, then is captured anyway with the judge told what was still loading.
- [ ] **A map whose tiles never load.** *(seen 2026-11-30 and 2026-12-08)* The Azure Maps tiles
  come over the network; when they don't arrive, the page settles on a grey map with its bubbles,
  and the judge may call the basemap missing. Tell the judge that a map's background comes from an
  online service and isn't part of the migration, or detect a tile-less map. *Since 2026-12-09 the
  judge's prompt says so (refine.judge); to close once a run shows it no longer reports it.*
- [ ] **Time visuals on pages without a screenshot.** *(2026-12-08)* Load times come from the
  judge's captures, so only pages with a Tableau screenshot are timed. Drawing every page once,
  with the same engine watch, would time them all, at about 5 s per page plus the slow ones.
- [x] **A model call that never answers hangs the run forever.** *(seen and resolved 2026-12-08,
  DEVLOG "Model calls get a time limit"; verified 2026-12-08 against a local server that never
  answers)* `llm/client.build_chat_model` set no timeout, and `AzureChatOpenAI` defaults to
  `timeout=None`, which the OpenAI client takes as "wait forever". A Book1 refinement sat on the
  agent's 8th call of round 1 for over 3 hours, its only open connection the Azure OpenAI
  endpoint, its Desktop held open. Each attempt now waits at most `T2PBI_AZURE_OPENAI_TIMEOUT`
  (default 120 s), with 2 retries; a call that gets no answer fails like any provider error.
- [x] **An LLM that stops answering should fail loudly.** *(raised and resolved 2026-12-08, the
  owner's decision, DEVLOG "An LLM that stops answering stops the run"; verified 2026-12-08 with
  the real CLI against a local endpoint that stops answering)*
  - **Before:** with the time limit, every step still degraded and moved on: about 80 minutes on
    Book1, a project of `BLANK()` measures, the cause spread over dozens of lines, and exit 1.
  - **Now:** the CLI checks with one test call before it starts, and after 2 calls in a row with
    no answer the run stops (`stop_without_llm`, exit 2). In the first pass no project is
    written; in refinement the project ends on its best round.
- [ ] **A run that measured nothing reads as a clean one.** *(seen 2026-12-08, DEVLOG)* Both of
  Book1's captures failed ("Host is not ready to accept operations", about 150 s each). The run
  reported them as INFO, found 0 problems, ran 0 rounds, "score 0 -> 0", and exited 0. On Book1
  every problem comes from the judge, so no picture meant no problems. A page that couldn't be
  captured should at least be a WARNING. And when *no* page due for judging could be captured,
  Desktop is unusable for this, which is the `lost` case, not "nothing to fix". The failure itself
  didn't reproduce (a scripted capture of the same project, and the rerun); if it recurs, note
  what Desktop shows (`bridge.dialogs`) when it happens.
- [x] **Edits can leave a required role empty.** *(seen 2026-11-26; resolved 2026-11-27)* The
  agent switched a visual to `stackedAreaChart` without its required `Category`; the PBIR
  validator caught it only in the review, which refused the change. Since 4.4b every save is
  validated and the error goes straight back to the agent, which can repair it before finishing.
- [ ] **The visual judge misses date granularity.** *(seen 2026-11-26)* It called Book1's daily
  area charts "monthly" in both runs (Power BI's axis labels are monthly even when the points are
  daily). Options: tell it to judge granularity by the number of points, or leave granularity to
  the structural layer, which checks it exactly. Yet in the refinement runs (one page screenshot at a time, same
  deployment) it flagged the finer date level correctly; the cause is unknown — compare the two
  paths before changing the rubric. *Since 2026-12-09 the refinement judge is given the sheet's
  shelves with their date levels and the visual's fields, and a date-level finding the exact
  `fields[...]` check already measures is dropped (DEVLOG). The corpus scorer's judge is unchanged.*
- [ ] **A setup wizard for a new migration (front end, later).** *(raised 2026-11-27; since
  2026-12-15 the supervisor UI's "New migration" form lists the pages and flags the ones with no
  screenshot, but doesn't take uploads or let you untick a sheet)* When the
  user starts a migration: upload the workbook, see the list of its sheets and dashboards (read
  from the Tableau IR), and upload screenshots per sheet — several allowed — with the missing
  ones shown before the run starts. It writes the layout the graph already reads
  (`screenshots/<sheet>/*.png`, see `samples/README.md`), so the graph needs no change. A place
  for a human-in-the-loop chat later. It should also show the pages the migration will create
  (dashboards and visible worksheets, per the page rule in DEVLOG 2026-11-27) and let the user
  untick visible worksheets nobody uses: the workbook can't say whether a visible sheet is a view
  people open or one the author forgot to hide. Hidden sheets need no screenshots, since they have
  no page.
- [x] **Book1's data lives outside the repo.** *(verified 2026-11-27; resolved 2026-12-16, DEVLOG
  "Clone, set up, run Book1")* The file is in `samples/Book1/data/`, and the workbooks read it by
  a relative path. The migration finds data files as Tableau does for a moved workbook
  (`ingest/data_files.py`): at the saved path, beside the workbook, or in a `data` folder beside
  it. Tableau publishes no terms for the Superstore file, and its website terms forbid
  distributing its materials without permission; the owner decided to commit it (2026-12-16).
- [ ] **A blank panel in Book1's "Sales by segment" small multiples.** *(seen 2026-11-26, not yet
  investigated)* The Desktop screenshot shows a fourth, unlabelled panel below the three segments
  — probably rows with an empty Segment. Tableau shows three.
- [x] **The LLM visual router hides provider errors.** *(verified 2026-11-26; resolved 2026-12-09,
  DEVLOG "Every LLM failure shown")* A failed call, an answer that isn't JSON, or a choice the
  catalog rejects now sets the decision's `llm_unused`, and the mapper reports a WARNING per
  sheet and an "LLM: unusable answer" event.
- [ ] **Grow the test corpus beyond Book1.** Only Book1 has real data; the other samples are
  synthetic. More data-backed workbooks are what turn the fidelity harness from a smoke test into
  a measure. *(2026-11-27: started.)* Five Tableau Public workbooks in `samples/local/`
  (gitignored), scored with `scripts/fidelity.py --local` on the derived checks: 741/903 (82%),
  no validator errors (DEVLOG). *(2026-12-03: 14 workbooks, each with Tableau screenshots;
  `fidelity.py --local --render` renders them in Desktop; 2895/3249 deterministic. DEVLOG
  2026-12-03.)* Still to do: workbooks covering dashboard actions, stories, filled maps and live
  (non-extract) sources.

- [x ] **Unpack a `.twbx` extract so the migrated report has data.** *(raised 2026-11-27)* Tableau
  Public workbooks carry their data only as a `.hyper` extract inside the package; the source
  the workbook names (an Excel or CSV file on the author's machine) isn't there. The migrated
  model points at that original path, so the report opens empty. Export each extract table to
  CSV with Tableau's Hyper API (`tableauhyperapi`, an optional extra) into the output folder and
  point the M partitions at it. Without the package installed, behave as today.
  *(done 2026-11-27)* Opt-in (`--use-packaged-data`; a migration keeps the live source by
  default): `unpack_extracts` exports every extract table to `<out>/data/*.csv` and the model
  loads those files. Verified in Power BI Desktop on all five corpus workbooks: each
  table's row count after refresh equals the extract's (773,955 rows for Australian Skills).
  Still open: the CSV path is absolute, so moving the project folder means repointing it.
  *(2026-11-30, 33e2d79)* A multi-table source flattened into one extract table now loads: every
  joined table reads the flattened CSV, lookup tables keep their columns with `Distinct`.

- [ ] **Workbooks whose only source is a published data source or an extract.** *(raised
  2026-11-27)* Some client workbooks connect to a Tableau Server published data source
  (`sqlproxy`), or only to an extract, and carry no database connection of their own. Their real
  source has to be found on the server (the data source's own connection) to migrate to a live
  connection; today the model gets an empty stub, or the packaged extract with
  `--use-packaged-data`.

- [x] **Groups, sets and bins become nothing.** *(seen 2026-11-27, corpus; resolved 2026-12-01,
  ee292e0 and 42f2704, DEVLOG)* Groups are `SWITCH(TRUE(), col IN {…}, "label", …)` calculated
  columns, sets TRUE/FALSE calculated columns. Numeric bins (a bin size) weren't in the corpus and
  aren't checked.

- [x] **Quick table calculations aren't migrated.** *(seen 2026-11-27; resolved 2026-12-02,
  8223216, DEVLOG 2026-12-03)* `pcto`, `pcdf`, `diff` and `cum` on a shelf are deterministic DAX
  measures along the sheet's addressing, bound in place of the plain aggregate. The scorer doesn't
  know them yet (below, "Scorer").

- [ ] **Shape marks used as icons or toggles.** *(seen 2026-11-27, corpus)* HR Attrition draws
  buttons and toggle switches with Shape marks and a constant calculation. No visual fits; they
  belong to dashboard interactivity (bookmarks, buttons), not to data visuals.

## Known gaps in Tableau migration

- [ ] **An out-of-date skip message.** *(verified 2026-12-16)* The "no mappable fields" warning
  (`mapping/visual_mapper.py`, `map_visuals`) still gives "a map or Measure Names sheet" as
  examples, but both are mapped now. Change the examples to what is really skipped.

- [ ] **Sheet swaps: the toggle isn't migrated.** *(seen 2026-12-09, DEVLOG "A layout stage")*
  hr_attrition shows its attrition trend monthly, and buttons swap in the weekly, quarterly and
  yearly sheets; spend_analytics swaps its trends the same way. Tableau records the sheets swapped
  out as zones of 0–1 px in a container (20 zones in the corpus), and the buttons as
  dashboard-object zones the parser doesn't read. The first pass shows what Tableau shows by
  default (the swapped-out sheets are hidden visuals) but nothing switches them: Power BI would
  need bookmarks and buttons, or one visual with a field parameter.

- [ ] **Stories are not migrated.** *(verified 2026-11-27)* Tableau's third sheet type (a
  sequence of story points, each showing a sheet or dashboard) isn't parsed at all. A sheet
  hidden because a story uses it, and on no dashboard, keeps a page of its own with a warning, so
  nothing is lost. A story could become a set of pages, or bookmarks with a page navigator.

- [ ] **A fix on a worksheet's page doesn't reach its copy on a dashboard.** *(verified
  2026-11-27)* `_map_dashboards` places a copy of each worksheet's visual on the dashboard page,
  and the two are written as separate `visual.json` files, which the refinement agent fixes in
  separate runs. In the last Book1 run they diverged: "Sales by Category" got its Tooltips field
  on its own page but not on the dashboard, and "Sales by segment" became stacked on the
  dashboard while its page kept the unstacked chart (that change was refused there). The derived
  checks don't notice, because a dashboard is checked only for which visuals it contains.
  Hidden sheets aren't affected: their only visual is the dashboard's. Options: check the
  dashboard copies like the page visuals, or apply an accepted fix to every copy.

- [x] **Date parts on shelves are ignored, so time axes plot by day.** *(verified 2026-11-25;
  resolved 2026-12-01, 42f2704: calculated level columns per level used, DEVLOG)*
  Tableau's `tmn:` (truncated month), `yr:`, `qr:` and similar prefixes reach `_resolve_field` in
  [visual_mapper.py](src/t2pbi/mapping/visual_mapper.py) as an aggregation code that
  `_AGG_FUNCTION` doesn't know, so the date becomes a plain column. Book1's "Sales by Category" is
  monthly in Tableau and a flat daily line in Power BI (seen in the step-0 screenshots).

- [x] **Custom worksheet titles are not migrated.** *(verified 2026-11-25)* Tableau keeps a
  sheet's title in `<layout-options><title><formatted-text>` as text runs with placeholders —
  `<Sheet Name>` and field inserts such as `<[State/Province]>` that show the current filter
  ("All"). The parser never reads it, so every visual is titled with the sheet name: Book1's KPI
  table should read "Executive Overview - Profitability …" and the tooltip sheet "Profit Ratio by
  City". Static text maps to the title; dynamic inserts need a measure-driven title.
  *(resolved 2026-11-27, first pass; DEVLOG)* The visual is titled with the static part of the custom title; dynamic inserts are still left out.
  *(2026-12-02, 8c986f8)* A parameter insert shows the parameter's saved value; field inserts are still dropped.

- [x] **Viz-in-tooltip sheets become ordinary pages.** *(verified 2026-11-25)* A sheet embedded
  in another sheet's tooltip (`<Sheet name=…>` in the tooltip text, e.g. Book1's "Tooltip: Profit
  Ratio by City") should become a hidden report-page tooltip (page.json `"type": "Tooltip"`,
  `"visibility": "HiddenInViewMode"`) used by the host visual; `map_visuals` makes every worksheet
  a normal page.
  *(resolved 2026-11-27, first pass; DEVLOG)* A hidden 320×240 tooltip page, linked from the host visual and from every dashboard copy of it; a `tooltip-link` derived check verifies the link.

- [x] **Tooltip encodings are not migrated.** *(verified 2026-11-25)* Fields on Tableau's tooltip
  shelf (Book1: `sum(Profit)` on both area charts) should go in the visual's `Tooltips` role;
  `_map_worksheet` in [visual_mapper.py](src/t2pbi/mapping/visual_mapper.py) only reads the colour
  encoding.
  *(resolved 2026-11-27, first pass; DEVLOG)* Measures on the Tooltip shelf go in `Tooltips` (Power BI tooltips take measures; dimensions there are left out).

- [x] **Count-of-table fields are dropped.** *(verified 2026-11-25)* Tableau's per-table row
  count (`Orders_4666…:cnt`, shown as "Count of Orders") doesn't resolve to a model field, so
  Book1's KPI table loses Count of Orders and Count of Returns. Map it to a `COUNTROWS` measure.
  *(resolved 2026-11-27, first pass; DEVLOG)* The model mapper adds a `COUNTROWS` measure, named as Tableau shows the field ("Orders (Count)"), for each logical table a sheet counts.

- [x] **Area charts are never stacked.** *(verified 2026-11-25)* Tableau stacks area marks by
  default; `_VERTICAL_TYPE` maps `Area` to `areaChart` (overlapping) rather than
  `stackedAreaChart`. Matters once colour splits are migrated.
  *(resolved 2026-11-27, first pass; DEVLOG)* Area marks map to `stackedAreaChart`; bars split by a colour dimension to stacked `columnChart` / `barChart`. An explicit "Stack Marks: Off" isn't read yet (below).

- [ ] **Map colour measures become bubble sizes.** *(verified 2026-11-25)* `_map_geographic`
  puts the first measure in `Size`; Book1's map colours states by profit ratio (a filled map).
  Azure Map colours by a measure through formatting, so this needs a formatting rule, not a role.
  Not promoted with the other agent fixes on 2026-11-27: the agent turned on the Azure Maps
  filled-map layer (`objects.filledMap.show`, `bubbleLayer.show` false) but left the measure in
  `Size`, and the judge moved only 2 → 3. Colouring regions needs conditional formatting whose JSON
  hasn't been verified in Desktop. Also open: when a Tableau map is filled (polygons) rather than
  symbols, since Book1's mark is `Automatic`.

- [ ] **"Stack Marks: Off" isn't read.** *(raised 2026-11-27)* Area marks and colour-split bars
  are mapped stacked, Tableau's default. A workbook that turns stacking off should map to
  `areaChart` / clustered bars, but the XML form of that setting isn't documented. As with
  hidden sheets: save a Book1 variant with Stack Marks Off and diff it.

- [x] **Dimension-role calculated fields become measures, so colour splits are dropped.**
  *(verified 2026-11-25; resolved 2026-12-01, 42f2704: row-level calcs are calculated columns,
  Book1's "Order Profitable?" split passes, DEVLOG)* Every calc maps to a measure in
  [model_mapper.py](src/t2pbi/mapping/model_mapper.py); Book1's "Order Profitable?" (a dimension,
  on the colour shelf) can't go in a `Series` role, so `enforce_wells` drops it and the chart loses
  its two-colour split.

- [ ] **Parameters are fixed at their saved value.** *(verified 2026-11-24; partly resolved
  2026-11-30, 29dc4e5)* Each parameter is a measure returning its saved value (display folder
  "Parameters"), which formulas and texts read. Still open: the interactive part, a what-if
  parameter or field parameter with a slicer over `allowable_values`. Keep the measure's name, so
  formulas don't change. Parameter-driven toggles (hr_attrition, web_traffic "Performance
  Scope") show only the saved state until then.

- [x] **Sort direction is never derived from the source.** *(verified 2026-11-24)*
  `sort_descending` defaults to `True` in [visual_decision.py](src/t2pbi/mapping/visual_decision.py)
  and is never set from the input; [visual_mapper.py](src/t2pbi/mapping/visual_mapper.py) only
  picks the sort *field* (the first measure). A gap since the shelf-aware mapping work on
  2026-08-28. Visible in Book1: the tooltip sheet sorts cities ascending by profit ratio, ours
  descending (the visual judge spotted it, 2026-11-26).
  *(resolved 2026-11-27, first pass; DEVLOG)* The sheet's own sort, else Tableau's default (the axis dimension in its own order); maps get none.

- [ ] **Unsupported connection kinds emit an empty-table stub.** *(verified 2026-11-24)* Only
  `textscan` (CSV), `excel-direct`, `sqlserver`, `postgres` and `mysql` produce real Power Query.
  Anything else (Oracle, Snowflake, BigQuery, extracts-as-source) migrates structure but no data,
  with a report warning. Add a branch in [powerquery.py](src/t2pbi/mapping/powerquery.py) as
  they come up.

- [ ] **`TableauWorksheet.datasource_names` and `TableauDashboard.worksheet_names` are parsed but
  unused.** *(verified 2026-11-24)* Harmless provenance today. Either use them for
  multi-datasource disambiguation or drop them from [tableau_ir.py](src/t2pbi/ir/tableau_ir.py).

- [x] **Number formats are not migrated.** *(verified 2026-11-25; resolved 2026-12-02, eca371c)*
  `mapping/number_formats.py` translates Tableau's `default-format` on columns, measures and
  row-level calc columns. Date formats (33 in the corpus) are still skipped.

- [ ] **Table-name duplicates are checked case-sensitively.** *(verified 2026-11-25)*
  `_check_duplicate_tables` in [model_validate.py](src/t2pbi/validate/model_validate.py)
  compares names exactly, but Power BI object names are case-insensitive (to our knowledge) and so
  are Windows file names: `Orders` and `orders` pass the check, then overwrite each other's
  `tables/<name>.tmdl` without any warning.

## First-pass gaps from the corpus loop

Seen in the 2026-11-30 to 2026-12-03 loop's renders (DEVLOG 2026-12-03); the evidence is in its
progress log. S-tiers as in the loop: S1 missing or empty, S2 wrong meaning, S3 wrong slice, S4
looks different.

- [ ] **The code can still generate circular dependencies.** *(owner, 2026-12-03)* Our check
  follows explicit references only. Desktop also counts context transition (a calculated column
  with CALCULATE or a measure reference depends on every column of its table) and `sortByColumn`.
  Write a model-level check that knows both and run it on the assembled model; until then a cycle
  surfaces only when Desktop refuses the project (DEVLOG 2026-12-03).
- [ ] **Manual sort order (S3), on branch `firstpass/manual-sort`, unmerged.** *(2026-12-03)*
  Tableau's Sort > Manual (about 40 sorts in 8 workbooks: pipeline stages, age bands, product
  groups) becomes a hidden order column and `sortByColumn`. The branch's account_management model
  was refused by Desktop with a circular dependency. Bisect its order columns on a copy, then
  merge with the check above. For a column that can't be ordered safely (bins over a FIXED LOD:
  sales_pipeline "Opp Sizes"), sort the visual by an order *measure* instead.
- [ ] **"Latest period vs previous" KPIs (S1).** hr_attrition "Trend - % Difference" shows an
  error tile. It's a LOOKUP % difference along a date on Detail, filtered `LAST()=0`. Tableau
  filters after computing; a Power BI visual filter applies before, so a Top 1 would lose the
  previous period. Faithful: keep the date in the visual, plus a visual-level filter on a LAST()
  measure.
- [ ] **Trellised donuts and pivoted highlight tables (S2).** hr_attrition: a donut per Gender /
  Department member (ours: one donut); the Survey Score tables lose their pivot (score across).
- [ ] **Filled maps (S2).** superstore_business Sales by State is a filled map in Tableau, a bubble
  map here; Azure Maps' filled layer is a formatting object still to be checked in Desktop (see
  "Map colour measures" above).
- [ ] **Value vs reference overlays (S4).** web_traffic "<KPI> Value vs Ref_Bar": the current
  period's bar drawn darker over its own month (a synchronized dual axis). Ours shows two series
  side by side.
- [ ] **Colours not yet migrated (S4).** Cell colours in tables, continuous (interpolated) colour
  scales, and the series of multi-measure charts whose legend `enforce_wells` drops.
- [ ] **Axes (S4).** Tableau's value axes start at zero; Power BI line and area charts don't
  (hospitality's check-in trend starts at 9,000). Explicit fixed ranges are rare on real value
  axes (3 in the corpus).
- [ ] **Filters not yet migrated (S3).** Relative-date filters without an anchor (they move with
  today's date: a Power BI relative-date filter), and a range inside a union with members
  (sales_forecast Upside).
- [ ] **Field inserts in titles (S4).** `<[ds].[field]>` in a sheet title (the current filter
  value) is dropped; parameter inserts already show their saved value.
- [ ] **A position within a partition (S1).** sales_summary "Accumulated Sales by Week of the
  Quarter": INDEX() on Columns, a line per quarter. Power BI needs a column on the axis, so it
  falls back to a table with a blank INDEX.
- [ ] **Desktop session calls have no timeout.** *(seen 2026-11-30)* When a Desktop stops
  answering, the render waits forever (ev2: 75 min). A per-call timeout recording the page as
  failed would keep a corpus run going (`desktop/session.py`, `desktop/modeling.py`).

## Decisions needed

- [x] **Which form should a date level take?** *(verified 2026-12-03)* The first pass writes
  calculated level columns and the scorer accepts them (`mapping/date_levels.py`,
  `fidelity/structural.py`; DEVLOG 2026-12-03).
- [ ] **Name agent-created date columns plainly.** The step 4.5 agent named its column
  "Order Date:month", the check's own spelling. The prompt should ask for a plain name
  ("Order Month") instead.
- [ ] **Scorer: generated measures and columns the derived checks don't know.** *(2026-12-03)*
  `fidelity/derived.py` matches bindings by exact name, so these first-pass changes read as lost
  checks although the pictures match Tableau. Each needs the owner's decision, since the scorer is
  the loop's yardstick:
  - quick-calc measures ("… (% of Total along X)"): 38 checks in 11 workbooks;
  - KPI cards' "<sheet> (callout)" / "(reference)": 17 `fields:no-extras`;
  - constant axis spacers (MIN(0)) expected as table columns: 6 checks, and they block dropping
    the spacer from Text-mark tables;
  - member aliases: visuals would bind `<name> (alias)` columns (Tableau's member aliases, 13/14
    workbooks), -85 checks and 3 Book1 oracle checks. That code waits in `stash@{0}`.
- [ ] **Other LLM providers?** *(2026-12-16)* t2pbi talks only to Azure OpenAI
  (`llm/client.py`, `config.AzureOpenAIConfig`), so someone with an OpenAI, Anthropic or local
  model can't run it. LangChain makes the client swappable. But the prompts, the Responses API
  setting and the prices were tuned on Azure's GPT models, and refinement needs a model that takes
  tool calls and images. Raised while making the repo runnable by others.
- [ ] **Reject a qualified reference to a column that doesn't exist.** *(2026-12-02)*
  `validate/dax.py` only warns on unknown references, because a Tableau formula can name source
  columns that aren't workbook fields. With packaged data, a qualified `'T'[x]` on a table we
  generated that matches nothing is certain to fail in the engine (sales_forecast "Near Term -
  Symbol": "Fix this"). Proposed: a repairable error for that case, warnings for bare `[x]`.

- [x] **Should validation errors stop the run?** *(decided 2026-11-27)* No: the project is always
  written, because a partial migration that opens beats none. Instead the CLI exits 1 when errors
  remain (`MigrationResult.errors`). After refinement, the validators' first-pass errors are
  replaced by what they report on the final files, so an error the agent fixed doesn't count.
  Validator errors are now on the agent's work list too (DEVLOG 2026-11-27).

- [ ] **Surface visual-mapping confidence and rationale, or drop them?** *(verified 2026-11-25)*
  `MappingDecision.confidence` and `.rationale` are filled by the rules, `DefaultRouter` and
  `LLMVisualRouter`, but nothing reads them: the "Review recommended" INFO issue in
  [visual_mapper.py](src/t2pbi/mapping/visual_mapper.py) says only who decided. Recommended:
  put both in that issue's `detail`, so a reviewer can triage low-confidence visuals first.
  With the agentic stage on the roadmap, low confidence is also a natural entry for the agent's
  work list.

## Open questions

- [x] **Is `reference_pbip/` a fixture or scratch?** *(resolved 2026-11-27)* Scratch: a blank
  project saved by Power BI Desktop in August, read by no code or test. Deleted, with its
  `.gitignore` line. Microsoft's validators now check our output's format, so there's no need
  for a Desktop-made reference; if one is ever wanted, File › Save as `.pbip` recreates it.

- [ ] **How should an apostrophe in a PBIR string literal be escaped?** Our writer doubles it
  (`'O''Neil'`, as in DAX), but `powerbi-report-author expr encode --kind string` returns
  `'O'Neil'`. Check which one Desktop reads correctly before titles with apostrophes ship.

- [ ] **How much does LOD → DAX translation actually get right?** The repair loop catches
  *syntax* failures, and reference errors are only warnings. Nothing measures semantic
  correctness. A small set of known-answer calcs with expected DAX would turn this from a guess
  into a number.

- [ ] **Range filters: what isn't the same as in Tableau yet (2026-12-16).** They are migrated
  (DEVLOG 2026-12-16, "Range filters"), with these gaps:
  - **A slicer can't widen them.** Like every sheet filter, a range is fixed on the visual. Where the
    dashboard also shows it as a slicer (Book1's Order Date), the slicer only narrows it: rows dated
    after the saved range stay hidden until the visual's filter is edited. Such a filter could go on
    the slicer alone, as its starting selection.
  - **No slicer for a measure.** Tableau's profit ratio slider has no Power BI equivalent: a slicer
    needs a column. The report says so.
  - **Blanks in a range that spans 0** stay in Power BI (a blank compares as 0); Tableau drops them.
  - **Reported, not migrated:** a range that keeps nulls too, and "no nulls" on an aggregate.
  - **Calculations the agent translates later** don't get their range filter back.

- [ ] **An Excel table (a ListObject) in an `.xlsx` doesn't load (verified 2026-12-16).** Power
  Query hands it over with its headers in place, and our `Table.PromoteHeaders` step then makes the
  first row of data the headers: the typing step doesn't find the columns. Sheets and named ranges
  are fine. Fix to try in `powerquery._excel`: promote headers only when the item's `Kind` isn't
  `Table`.

## Parked

- **The pipeline can't see the data Power BI loads.** *(raised and parked 2026-12-16)*
  - **Found by:** Book1 opened in Desktop shows "Orders: 10,194 rows loaded. 200 errors."
  - **Cause:** the source's Postal Code has 200 Canadian codes stored as text (`M7A`). The model
    types the column `int64`, as Tableau's own metadata does (`integer`, I8). The rows load, and
    those cells load blank (checked with DAX on the open model).
  - **Book1's postal codes are fine** (its dates weren't: DEVLOG 2026-12-16, "Dates from a legacy `.xls`"): Tableau also
    makes text in a numeric Excel column Null, and no sheet uses Postal Code (only the drill
    path). Not confirmed: the 11 ZIP codes stored as text (`05401`), which Power BI reads as 5401,
    may be Null in Tableau.
  - **Why nothing caught it:**
    - The `desktop` node's XMLA refresh only fails on a source error; cell conversion errors load
      blank, and the run reports "data loaded".
    - No check compares data: the checks are structural, and the judge compares screenshots by
      eye.
    - The same class of bug hit sales_summary before (`t`/`f` booleans blank on every row), and
      was found by hand.
    - `Table.TransformColumnTypes` gets no culture, so text is parsed in the model's (`en-US`,
      measured on an en-AU machine), whatever format the file uses.
    - Refinement did see Book1's wrong dates (the judge, S2), but the agent can't edit a source
      query, so it set them aside.
  - **Proposed, in order:**
    1. A data parity check after the refresh. DAX per table: rows, and per column blanks,
       distinct count, sum or min/max. Compared with Tableau's side: the packaged extract
       (`tableauhyperapi`), or else the source read with Tableau's typing rules. Compare each
       source table, not joined rows. A difference becomes a "data" problem with both numbers.
    2. Count conversion errors before writing the M, by testing source values against the M
       types (works offline).
    3. Deterministic M fixes:
       - When Tableau is Null too, `Table.ReplaceErrorValues` to null, noted in the handover.
       - When Tableau keeps the value, fix the type.
       - For a CSV with day-first dates, the culture its dates are written in.
  - **Decision needed when picked up:** for a value Tableau drops, stay faithful (blank, the
    recommendation) or keep it (text, which differs from Tableau).

- **Turning recurring agent fixes into reusable rules** — at run time (approved fixes retrieved as
  examples, or declarative rules the deterministic pass reads) or as code through CI/CD.
  Discussed 2026-11-25 and deferred as too complex for now. If it is picked up, the first piece
  is a structured record of every change the agent makes, since every tier is built from those
  records.

- **Source-pluggable refactor (Spotfire support)** — branch `refactor/source-pluggable`, pushed,
  not merged. Splits the code at a tool-neutral source IR, renames the package `t2pbi` → `x2pbi`,
  and adds a Spotfire adapter stub. Its own `docs/DEVLOG.md` records the reasoning. Parked
  2026-11-24 to focus on Tableau; it branched from `main` at `f691613`, so expect conflicts
  with any `main` work done since.
