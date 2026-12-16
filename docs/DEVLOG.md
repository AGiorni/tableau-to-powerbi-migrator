# Development log

Why things are the way they are. Decisions, the reasoning behind them, and the traps found the
hard way — the things a `git diff` shows *what* changed but never *why*.

**Format:** newest entry first. Add an entry when a decision is made, reversed, or a
non-obvious constraint is discovered — not for routine changes, which commit messages already
cover. Keep [BACKLOG.md](../BACKLOG.md) in sync when an entry opens or closes work.

---

## 2026-12-16 — Range filters: Tableau's quantitative filters, as visual-level filters

**The bug.** The parser skipped every `<filter class='quantitative'>`, and the report didn't say so.
In Book1, every sheet keeps only `profit ratio` between -0.3285 and 0.3698, so Power BI's sales charts
showed points that Tableau hides. Refinement saw wrong values, and the agent tried to fix them with
axis settings.

**What Tableau does.** It tests a raw field (`none:`) on each row, and an aggregate (`usr:`, `sum:`)
on each mark. Book1's source file proves the second: dropping each month, category and
profitable/unprofitable point whose ratio is out of range removes 49 of 286 points and leaves sales of
2,117,485, exactly the total on Tableau's sheet. Without the filter it is 2,326,534.

**The decision.** The range becomes a visual-level filter: on the column for a raw field, on the
measure for an aggregate. Power BI tests a measure filter on each point the visual draws, at the
visual's own level of detail, so it matches a mark. In detail:
- **Long fractions are rounded outwards, to 10 digits.** Tableau saves a slider's end as the exact
  value of the mark there, and Power BI's sum of the same rows can differ in the last digit. Exact
  bounds could drop that mark: on Book1's map, New Brunswick.
- **A one-sided range also says "is not blank".** A blank compares as 0, so "at least 0" would keep it.
- **An untranslated calculation gets no filter.** It is `BLANK()`, so a range on it could hide the
  whole visual. The report says the filter was left out.

**Verified** in Desktop, on copies of a Book1 run (first pass and round 5): Technology in November 2026
drops from about 50K to about 36K, as in Tableau, the KPI totals don't change, New Brunswick stays on the map, and
Moncton (-0.3285) stays first in the tooltip. One-sided ranges were tried on the same charts. In the
samples' output only the filters of Book1 and Book1_hidden changed; the local corpus scores the same.
What is still approximate or only reported is in BACKLOG.

---

## 2026-12-16 — Dates from a legacy `.xls`: read the sheet twice

**The bug.** On the owner's machine (en-AU), 6,064 of Book1's 10,194 order dates loaded blank and the
rest had day and month swapped, so both sales charts were wrong. Nothing reported it as an error.

**The cause.** Power Query reads `.xls` (and `.xlsb`) through the Access engine, ACE, which gives
each column one type. We read the sheet without declaring its headers, so the header row made every
column text, and ACE writes dates in the machine's format: `13/09/2023`. The model then parses that
text in its own culture, `en-US` (`model.tmdl`), not the machine's. On a month-first machine the two
agree, which hides it.

**What was measured** (Power BI Desktop, each read side by side):

| Read | `.xls` | `.xlsx` |
|---|---|---|
| `null`, then `PromoteHeaders` (what we had) | Dates are text. Texts are complete. Names are right. | All right, except an Excel table (BACKLOG). |
| Headers declared (`true`) | Dates and numbers are real values. A column that starts with numbers loses its texts (`05412` after `99`). A `.` in a header becomes `#`. | Dates are right. A header that is a date gets another name. |

**The decision.** Neither read of an `.xls` is right alone, so `powerquery._legacy_excel` uses both:
names and text columns from the first, every other column from the second. A table with text columns
only keeps the usual query. `.xlsx` is unchanged: its dates were never wrong, and Microsoft advises
against the header argument there.

Rejected:
- **Declaring the headers, alone.** It fixes Book1, but a ZIP code kept as text would load blank, and
  a table with a column like `Cust. No` wouldn't load.
- **A culture in the typing step.** The right one is the refreshing machine's, which M can't see:
  `Culture.Current` gives the model's.

**Verified.** In Desktop, with the generated query: Book1's dates run from 2023-01-03 to 2026-12-30
with none blank, sales, profit and quantity totals are unchanged, and the Consumer segment's best
months match the file's (59,728 in September 2023). One test sheet saved as `.xls`, `.xlsb` and
`.xlsx` loads the same rows. In the samples' output, only Book1's `Orders` query changed.

**A side effect:** Postal Code, a whole number in the model, now loads blank for the 11 ZIP codes the
file stores as text (`05401`); they used to load as 5401. Not checked against Tableau; no sheet uses
them.

---

## 2026-12-16 — Clone, set up, run Book1

**The aim (the owner's).** A colleague clones the repo, enters their own Azure OpenAI deployment
and runs t2pbi on their machine. Three things stood in the way:
- **Book1's data wasn't in the repo.** Its workbook named the Excel file by a path in the
  owner's Downloads folder, so the migrated model loaded nothing anywhere else.
- **Setup was a dozen manual steps:** Python, Node, .NET, two `npm ci`, a UI build, a
  `dotnet publish`, `.env` and the EULA.
- **The CLI's checks stop at the first missing group** (validators, then Desktop's tools, then
  the LLM). A newcomer fixes one, tries again, and meets the next.

**The decisions:**
- **Book1 is the only example shipped** (the owner's decision). The Tableau Public workbooks of
  `samples/local/` belong to their authors, and this repo is public. Book1 carries its
  screenshots, and now its data, `samples/Book1/data/sample_-_superstore.xls`. Tableau publishes
  no terms for that file, and its website terms forbid distributing its materials without
  permission. The owner decided to commit it anyway.
- **A setup script, not Docker.** Every run opens its project in Power BI Desktop, which needs a
  signed-in Windows session with a real window. A Linux container can't run it, and a Windows
  container has no desktop for it. `scripts/setup.ps1`:
  - checks the prerequisites and offers winget for what's missing, asking first, with no
    `--accept-*` flag, so winget shows each package's agreements;
  - installs or builds each piece, skipping what's up to date;
  - fills the empty lines of `.env`, the key typed hidden;
  - ends with `t2pbi check`.

  It runs in Windows PowerShell 5.1, the one every Windows has. The EULA line is written only if
  the person types `yes`, so the operator accepts it, not code.
- **`t2pbi check` lists every missing piece at once,** each with how to get it (`check.py`). It
  reuses `missing_validators()` and `missing_desktop()`, so it can't disagree with what a run
  refuses. It adds the prerequisites themselves: Python, git, Node, the .NET 8 runtime, Desktop
  installed, the UI, the LLM's test call. It prints whether a setting is there, never its value.
- **Data files are found as Tableau finds them** (`ingest/data_files.py`, in the `ingest` node).
  The order:
  1. the saved path (relative to the workbook if relative);
  2. the same name beside the workbook;
  3. in a `data` folder beside it.

  A file found gets its full path, since Power Query's `File.Contents` needs one. A file found
  nowhere keeps its saved path with a warning: the project still opens, without its rows. The
  workbooks now say `data/sample_-_superstore.xls`, which also takes the owner's user name out
  of them.
- **CI runs `setup.ps1 -NonInteractive`** instead of its own install steps, so each CI run proves
  the script on a clean Windows.

**Found on the way:**
- **From PowerShell, call `npm.cmd`, never `npm`.**
  - The trap: in PowerShell, `npm` resolves to `npm.ps1`, the wrapper Node installs. It re-reads
    the text of the line that called it, cuts the length of the name it was called by off the
    front, and runs what's left.
  - What happened: setup's first run in a fresh clone called it as `& $exe @arguments` and lost
    "& $". npm read `exe ci`, completed `exe` to `exec`, and fetched and ran a registry package
    named `ci`.
  - Why no harm came of it: that package (MIT, by a known author) happens to run `npm ci`. Then
    `npm run build` became `npm exec run build`; npm fetched the `run` package's manifest, found
    no program in it, and failed.
  - The fix: `npm.cmd` passes its arguments as given. The stray package was removed from npm's
    cache.
- **The validator needs the .NET 8 runtime, not just an SDK from 8 on.** `tmdl-validate` targets
  `net8.0` and is framework-dependent, and .NET doesn't roll forward to a new major version.
  This machine builds it with the 9 SDK and runs it on a separately installed 8 runtime. So the
  check asks for the 8 runtime, and setup accepts any SDK from 8 on.
- **A stale `PBI_DESKTOP_PATH` is harmless.** The owner's named a Store folder that an update had
  renamed. `bridge.desktop_exe()` ignores a path that names no file and looks the Store install
  up, so the check passes it with a note rather than failing.

**Verified:**
- `snapshot_outputs.py` before and after: only the Excel path in Book1's and Book1_hidden's
  Orders and Returns tables changed, and superstore gained the new warning for `/data/orders.csv`.
  The snapshot now masks the repo's folder (`<repo>`), which differs between checkouts.
- `fidelity.py --local`: 2895/3249 derived checks and 826 validator errors, as before.
- `setup.ps1` in a fresh clone of the branch, in Windows PowerShell 5.1:
  - From nothing, it built everything and took the endpoint and deployment from piped answers.
    The hidden key prompt reads the console, not piped input, so the questions after it (key,
    reasoning model, prices, EULA) weren't tested this way.
  - Run again with `-NonInteractive`, it skipped every step (16 s), and `t2pbi check` named the
    missing EULA.
  - With the owner's settings copied in, `t2pbi check` passed, the LLM's test call included.
- A first pass of Book1 from that clone, 4 model calls, $0.01. Both tables read
  `<clone>\samples\Book1\data\sample_-_superstore.xls`, and Desktop opened the project and loaded
  its data, with no error.

## 2026-12-16 — The architecture diagram is for reading at a glance

**The owner's decision.** The graph on `docs/architecture.html` had become too cluttered to follow.
It is there to understand at a glance what goes on, not to copy the LangGraph graph exactly.

**What changed:**
- Four nodes are no longer drawn:
  - `stop_without_llm`: that the whole run needs an LLM is enough to know;
  - `extend_refine`: more rounds for a finished run;
  - `prepare_workspace`: the git baseline and the screenshots matched to pages;
  - `close_desktop`: reached only by `open_desktop`'s route that skips refinement.
- Their routes go with them. One arrow, `open_desktop` → `fix_layout` (refine), is drawn across
  `prepare_workspace`.
- `pause` moved beside `open_desktop`; in its old place, `fix_layout`'s reopen route crossed it.

**How.** The spec still lists every node and route, so the tests still hold it to the graph, and
each node's card and the state tables are complete. A node is marked `"hidden"`; `shortcuts` draws
a route across it, and a new test checks that it stands for real routes. A line under the drawing
names what isn't drawn, each name opening its card.

## 2026-12-16 — What the judge can't see, and a redesign visual by visual

**What prompted it.** One of Book1's set-aside problems was an S2 on the map's colour:
`Executive Overview::judge: sheet 'profit ratio by geography' colour`. The owner asked whether it
was a problem at all, or a fix our checks can't confirm.

**What was found** (Book1's run `2026-12-15_1121`, checked with DAX on the open model):
- **The fix was right.** The map's fill and its legend card share their scale measures. Their
  minimum and maximum match with no filter, with Region = West and with Category = Technology.
  - The sibling "fields" problem was false too: the map's tooltip is the "Tooltip: Profit Ratio
    by City" page (`visualTooltip`).
  - Since round 5 the judge had answered "does not establish that it updates" at 8 looks.
- **A real problem the judge can't see.** Clicking a state on the map filters the legend card,
  so the card reads "-0.1512 to 0.0000" for Texas while the map keeps its full scale. Checked
  under the state's filter, not by clicking.
- **The judge's answers stick.**
  - 138 of 157 earlier findings were answered "still" (88%).
  - A finding it doesn't mention is carried over. A finding it doesn't repeat counts as resolved
    and later "comes back" (8 did). The KPI title came back in rounds 7 and 10: the finding is
    about a title that follows the selection, which no still picture settles.
- **The rounds did little.** 15 of 48 targets were resolved in the round that took them on.
  Rounds 1, 2 and 5 resolved none of their 5. The agents were 86% of the $5.71 spent, the judge
  14%.
  - The agent fixing problems has no tool to look at what it changed. Its round summaries say
    "Desktop rendering was not verified".
  - Each round spread its 5 targets over 4 or 5 visuals.

**The owner's decision.** Refinement is to be redesigned visual by visual. For each visual:
compare the Tableau sheet with the Power BI visual, fix it, check it independently, then go to
the next. The work happens in parallel on `feature/visual-cycle`; this branch keeps the rounds.

The details, and the proposals not yet decided ("can't tell" as a verdict, code checks for
behaviour, a verifier apart from discovery), are in BACKLOG, "The judge can't settle what it
can't see".

## 2026-12-16 — The UI's banners: open problems only, one per kind, and a click lists them; a severity legend

**What prompted it.** After 12 rounds, Book1's run page had 13 "Came back in round N" banners
above the tabs.
- **You couldn't tell them apart.** Each was one line cut off with "…", and most began the same
  way ("Executive Overview · visual 'Sales by …").
- **They never went away.** A banner came from the problem's history (`came_back_in_rounds`),
  whatever its status now, so 10 of the 13 were about problems already resolved.
- **A click didn't help much.** It opened the problem's row in its status's list, among 25
  resolved problems.

**The owner's decision.**
- **A banner only while its problems are open.** A resolved or set-aside problem gets none; its
  row keeps the history ("Came back in rounds 7, 10").
- **One banner per kind** (came back, tried twice or more), naming its problems. `Signal.keys`
  lists them, and `Signal.label` names the filter chip.
- **A click lists exactly those problems** under a chip of their own. The chip's ×, or any
  status chip, goes back to the usual lists.

The run-level banners (a round that resolved nothing, a used-up call budget, LLM trouble) are
unchanged.

**A severity legend** (the owner's request, the same day). A new user didn't know what S1–S4
mean.
- A legend sits under the problem filters and above a page's judge findings.
- Every S badge explains itself on hover ("S4, looks different: …").
- The words are in `ui/words.py` (`SEVERITIES`, `SEVERITY_NOTE`), taken from the scale the judge
  is given. `test_ui_words` checks that they cover S0–S4, the range a problem's severity allows.

**Verified:**
- `test_ui_runs`: one banner per kind with its keys, and none once its problems are no longer
  open.
- Book1's run: 1 came-back banner for 3 open problems, down from 13.
- Screenshots at 1280 and 720 px: the click lists the 3 problems with their descriptions, and
  "Open" brings back the usual list.

## 2026-12-15 — One problem, one row: titles from a measure, and the layout agent's leftovers

**What prompted it.** Book1's first extension (rounds 6–10) took its problem list from 29 rows
to 37, and 15 problems came back. A problem that comes back isn't counted again: it reopens its
row, keyed `<page>::<check>`. Of the 8 new rows:
- 3 came from a wrong check;
- 2 were the judge's set-aside problems filed again by the layout agent;
- 3 were genuinely new.

Of the 15 that came back:
- 6 were titles;
- 5 were the layout agent renaming its own leftovers;
- 4 were the judge mentioning again what it had stopped mentioning.

**The title check read a title bound to a measure as no title.**
- Round 7's judge found that the three titles showed a fixed "All" where Tableau's follow the
  State/Province selection.
- Round 8 made them measures, `"Sales by Category " & [Selected State or Province Caption]`: the
  faithful translation.
- `fidelity/project._title` reads only a literal title, so the check said "got None, want 'Sales by
  Category'". Round 10 obeyed it and put fixed text back, without "All". The judge flagged that,
  and the run ended on worse titles than round 8 had.
- `report_files.title_text`, which the agents and the judge get the files through, had the same
  blind spot.

Now:
- `title_expression` reads a literal or a measure;
- `read_project` gives a measure-bound title the text its DAX starts with (also as `CONCATENATE`'s
  first argument);
- the check compares that text, a suffix allowed as before;
- a measure whose text the files can't tell (`SELECTEDVALUE(...)`) passes, and the judge sees it
  drawn;
- the agents' and the judge's view of the files shows the measure and its DAX, so "a selection-driven
  title" is now documented for the judge;
- the check's detail names Tableau's inserted fields: `want 'Sales by Category', then the filter
  values of State/Province`.

A fixed title still passes: requiring the dynamic part waits until the first pass can emit it
(BACKLOG).

**The layout agent's leftovers had no stable identity.**
- **The aspect it picks was part of the key** (`layout-left: visual '<x>' <aspect>`). Sales by
  Category went unreadable-text → needs-other-type → unreadable-text → needs-other-type: each
  switch counted as one problem resolved and another one new.
- **Unlike the judge, it wasn't shown its earlier leftovers,** nor the page's other problems. It
  filed the judge's set-aside date-range and profit-ratio problems again under its own keys, and
  filed "the plotted values differ" as unreadable-text. Its prompt invited that: severity 2 was "it
  shows something else than Tableau".

Now:
- leftovers are keyed by visual alone, `layout-left: visual '<x>'`, the aspect in the note; a second
  `leave` on the same visual merges into the first;
- its brief lists what it left on earlier looks (record again what is still so; what isn't
  recorded again counts as fixed) and the page's other problems that aren't resolved (don't file
  them);
- the prompt says a difference in what a visual shows isn't layout.

A saved run keeps its old keys: resumed or extended, it sees them resolved and the new ones appear,
once. The ledger reads both forms.

**Verified:**
- **Book1's real files** (`out/Book1/2026-12-15_1121`, rounds 8 and 10 checked out of its git):
  round 8's three title checks failed before the fix and pass after it, reading `Sales by Category`
  from the measure `Sales by Category Title`. Round 10's fixed titles pass both before and after.
- **Tests:**
  - round 8 replayed on Book1's project (`test_refine_agent`);
  - the measure forms, and a failure's detail (`test_fidelity_structural`);
  - one record per visual, and the brief's two lists (`test_layout_agent`, `test_layout`);
  - the second layout look told its first leftover under the same key (`test_graph`);
  - the ledger reading both key forms;
  - the layout agent refused a change to the measure a title comes from.

  The snapshot compare and the local corpus show no change: the first pass writes literal titles.
- **Not yet verified on a real run:** whether the agent now re-uses its leftovers and leaves the
  judge's alone is for the next real run to show.

## 2026-12-15 — More rounds for a finished run; no more "set aside" banners

**The owner asked for rounds past the limit** once a run has finished (Book1 ended at 5 of 5,
with 5 problems open and 7 set aside). `t2pbi resume <out> --more-rounds N` gives a finished run N
more, with `--add-budget` if it has a budget; the UI asks for them from a "More rounds" box in the
hand-off panel. This was one of the parked steering items, built on its own.
- **The rounds count from where the run ended:** the new limit is its last round plus N, written
  to `run.json` before the run goes on, so the UI's stage track shows the new rounds at once.
- **Open first, then set aside** (the owner's rule, 15 Dec). The extra rounds work on the open
  problems the agent can change. Once none is left, `plan_round` takes its targets from the ones set
  aside (`problems.retryable`): each goes back in the queue with 0 attempts, and its note says it
  was retried. Reconcile's usual rules then apply: not resolved in 2 rounds, or skipped again, and
  it is set aside again. A run never extended plans exactly as before; `route_rounds` only
  counts the set-aside ones in a run that has been extended.
- **A new node, `extend_refine`, reached from START as `recover` is.** `pipeline.resume`
  starts the finished thread again with `{"extend": ...}`, the way `recover` re-enters a saved run.
  The node:
  - commits edits made in the project since the run ended as "Changes after round k, not the
    agent's", so they are kept, show in git, and are measured with the rest;
  - clears `llm_stopped`, for a fresh attempt;
  - records the extension, which the handover's summary names.

  Its route goes to `plan_round`, or to `pause` when the budget is spent and none was added.
- **Refused while Power BI Desktop has the project open** (CLI and UI, via a new
  `bridge.showing`). That Desktop is most likely the user's own, from "Open in Power BI Desktop",
  perhaps with unsaved changes; the rounds open their own and rewrite the files under it.
  Also refused: a run that didn't refine, whose project is gone, or with nothing left to work on
  (`pipeline.check_more_rounds`), and any run that hasn't finished (a paused one still has rounds;
  resume carries it on).
- **`recover` doesn't put the files back when `extend_refine` was cut off.** `files_at` is still the
  end of the run, from before the user's edits, so restoring it would undo them; the node only
  adds a commit, so it is safe to run again.
- **Known edge:** if `finalize_refine` went back to an earlier round (the last one broke the
  project), the first extra round plans from the last round's list; the assessment after it
  re-measures the whole list.
- **The box's figures:** what the rounds would work on (open, then set aside), and what a round
  has cost so far (the agent's, the layout agent's and the judge's spend, over the rounds that
  ran; it includes the first look's, so it errs high). The budget field defaults to that times N,
  rounded up to the half.

**Picking the problems** (the owner's request, later the same day). The user can choose what the
extra rounds work on: `--problem KEY`, once per problem, or the box's "Choose the problems"
checklist (the open problems in the rounds' order, then the set-aside ones; nothing ticked).
The owner's decisions:
- **Only the picked ones.** `plan_round` targets the picks still open. `extend_refine` reopens a
  picked set-aside one with 0 attempts ("picked for more rounds (was set aside: …)"). `_work_left`
  ends the rounds once no pick is open, even with rounds left and other problems open. Problems
  found along the way go on the list, untouched.
- **Optional.** Without picks, the order is as above.

The picks are saved in the `Extension` (the latest one's count), so a pause or a recovery keeps
them. A key that isn't on the list, is resolved, or whose cause the agent can't change is refused
by `check_more_rounds`, with the key named. The UI passes each key as `--problem=KEY`, so a key is
never read as an option.

Verified offline (`test_extend`): one pick on Book1, 3 rounds asked. It was targeted in rounds 2
and 3, set aside after its second try, and the run ended there, with its third round unused.

**The "set aside" banners are gone.** They repeated the problem list's "Set aside" filter, and a
problem picked from one stayed listed whatever status filter was chosen next. Picking a problem
from the signals that remain ("came back", "no progress") now switches the list to its status and
scrolls to it.

**Verified offline:**
- `tests/test_extend.py`: extension, edits kept, a pause for budget, recovery, open-then-set-aside,
  and the refusals;
- `test_cli`: the round limit, the Desktop refusal, `--finish`;
- `test_ui_runs` / `test_ui_server`: the box's figures and the endpoint's refusals;
- the snapshot compare against main.

A real extension is the owner's to start: it costs money.

## 2026-12-15 — What a finished run hands over, and the agents' 1 GB of checkpoints

**The UI didn't say where the work was.** The owner's first run from the UI (Book1, $2.93 of a
$3 budget, 5 rounds) finished, and its page looked like a running one's: nothing named the
project's path or showed the handover. Now a finished run leads with a hand-off panel:
- **The deliverables, each with its full path and a button:**
  - the project, opened in Desktop from there;
  - the handover brief, shown as a page in a Handover tab, the run's first tab;
  - the problem ledger;
  - the data snapshots of a packaged run;
  - the git history of the rounds.
- **Where to start:** the handover's "Still open" section.

Every run's header also names its folder.

- **A finished run opens the project itself, not a copy.** A copy (`open_copy`) is for a run that
  can still go on: its own Desktop may have the folder open, and saving there would overwrite
  the agent's work under git. A finished run has nothing left working in that folder. The
  project is what the developer carries on from, and their changes show in git on top of the
  last round. The server refuses `project` for a run that hasn't finished (409).
- **Paths never come from a request.** `POST .../open {what}` names one of four things, and the
  server works out each path from the run's state.
- **The handover is rendered in Python, with raw HTML off** (markdown-it-py, CommonMark preset
  with tables). The brief holds what the LLM wrote and names from a third-party workbook, so the
  page must show any markup in them as text. Book1's handover has a DAX measure that builds an
  SVG: it shows as code. markdown-it also refuses `javascript:` links. The page puts the HTML in
  with `dangerouslySetInnerHTML`, safe only because of this. Keep the renderer's `html: False`.
- **A run's start time comes from its event log's first line.** `process.json` says when the
  latest session started, and a resume rewrites it, so a resumed run showed its resume time.

**The agents' checkpoints: a subgraph inherits the run's checkpointer.** Book1's
`.t2pbi/checkpoints.sqlite` was 1.19 GB:
- 460 checkpoints in `fix_layout`'s namespace and 335 in `fix_round`'s, up to 5 MB each;
- the run's own 54 checkpoints, 5 MB in all.

A graph compiled with no checkpointer of its own (`create_agent`'s default) and invoked inside
a node picks the parent's up from the config (`pregel/main.py`). The agents' graphs therefore
saved their whole conversation, screenshots included, after every model and tool call. Nothing
reads those checkpoints: a run never pauses inside a round, and `recover` redoes a cut-off step
from its start.

`run_agent` now builds the agent with `checkpointer=False`. LangGraph then uses none, even with
one in the config. The agent's namespace still comes from the run's config, so cost by step and
the live log still charge its calls to `fix_round` or `fix_layout`.

Verified by `test_pause.py`'s budget test, a saved run whose round runs a scripted agent:
- it asserts the checkpoint file holds only the root namespace;
- the assertion fails without the fix;
- its existing check that the agent's call is charged to `fix_round` still passes.

A real run's file should now be a few MB; to be checked on the next one.

**The handover's wording.** A pause now reads "why; decided: what", one line per pause, where it
used to read "Paused at your request. continue." A round's summary no longer ends in "..".

---

## 2026-12-15 — A supervisor UI, iteration 1: watch a run, and control it

**The owner's decisions** (15 Dec, from a brainstorm in another session; sketch in
`notes/UI_catchup.html`):
- **Who it's for:** the owner first, but consultant-ready: plain words on every screen, with file
  names, diffs and logs one click away.
- **Stack:** FastAPI, with a React front end (Vite, TypeScript).
- **One process per run.** The UI starts `python -m t2pbi migrate|resume` and only reads run
  folders, so closing it leaves a run going, and the graph stays the only runner.
- **Two stop buttons:** "Pause at the next stop point" (through the `pause` node, losing nothing)
  and "Stop now" (the process ends; crash recovery redoes the step on resume).
- **First iteration: the monitor and the controls.** Steering (telling the agent what to work on)
  is **parked** for its own session.
- **The report:** the page view (Tableau beside Power BI, per round), and a button that opens a
  copy of the latest round in Desktop, never the folder the run works in.
- **Starting a run:** a short form now; the full setup wizard later (BACKLOG).

**Is a run alive? A heartbeat, not a process id.** `control.Heartbeat` writes
`.t2pbi/process.json` every 2 s, and the run counts as running while its beat is under 10 s old.
- **Why not the pid:** Windows reuses pids, so a live pid doesn't prove it is our run, and
  checking it would need psutil.
- **What it tells apart:**
  - a beat that has stopped is a run that was killed;
  - an exit code with no checkpoint is a run that couldn't start, for example a missing
    validator.

**"Stop now" asks the run to stop itself.** The UI writes `.t2pbi/stop.request`. The run's
heartbeat thread sees it and calls `_thread.interrupt_main()`, so the CLI goes through its Ctrl+C
path:
- Desktop is closed in `_run`'s `finally`, and the run exits with 130;
- `recover` redoes the step on resume.

The UI doesn't send a signal: a child started with `CREATE_NEW_PROCESS_GROUP` ignores Ctrl+C, and
`CTRL_BREAK_EVENT` would skip that cleanup. `interrupt_main` only takes effect when the main
thread runs Python again, so a call stuck in C (a socket read) delays it. That's why the UI waits
30 s and then forces the stop:
- it runs `taskkill /T /F` on the run's process;
- it closes only the Desktop showing this run's project (`bridge.close_showing`, the check
  `recover` makes).

**"Pause" is one more reason at the existing gates.** No new route was added.
`nodes._pause_due` = a run that can pause, AND either its budget is spent or a pause was asked
(`.t2pbi/pause.request`). The `pause` node gives `"asked"` as the reason. It clears the request
only after `interrupt()` returns: the node runs again on resume and must give the same answer.
`migrate()` clears requests left from an earlier run in the same folder, and the CLI clears a
request the run ended without using.

**What the UI reads, the run writes:**
- **`events.jsonl`:** the `RunRecorder` appends each step, model call, tool call and LLM failure
  as it happens, with a session number; `resume` adds a session.
- **One capture per round:** each round's page capture is kept as
  `.refine/shots/round-<n>/<page>.png`, so the page view can move between rounds. Runs from before
  this fall back to the latest capture.
- **Display logic in Python:** the views are built in `ui/runs.py`, where pytest covers them,
  and every node needs a plain name in `ui/words.py`.

**Safety:**
- the server listens on 127.0.0.1 and checks the Host header (DNS rebinding);
- a POST needs the `X-T2PBI` header and our own Origin, so a web page can't start processes;
- run ids are folder paths that must resolve inside the runs root.

**Verified:**
- offline tests for the control files, the gates, the recorder, the reader and the server
  (`Popen` and Desktop faked);
- the screens in headless Edge at 1280 and 720 px, over the Book1 run of 14 Dec and over offline
  run folders (paused, cut off, couldn't start, finished).

Not yet verified: a real run started, paused, stopped and resumed from the UI.

**A trap for screenshots of the UI:**
- `msedge --headless --screenshot` shoots at the load event, before the page's data arrives;
- `--virtual-time-budget` never ends, because the live stream keeps the page busy;
- what works: shoot through the DevTools protocol (`--remote-debugging-port`, wait,
  `Page.captureScreenshot`).

---

## 2026-12-14 — Verified on Book1 with GPT-sol: the layout stage, a crash, a budget pause

The owner asked for a real test on Book1 within $3 before the branch goes up for review. The run
was `out/Book1/2026-12-14_1739_41ec4b`, on GPT-6.2 Sol at high reasoning effort, with a $1.00
budget.

**Power BI Desktop had to be started differently.** The Store updated Desktop to 2.160.1233 after
9 Dec. Started by its file path, as the Bridge CLI does, it now refuses ("spawn EPERM"; PowerShell:
"Access is denied"), even outside the sandbox and with Desktop open. Started from the Start menu,
or by opening a `.pbip` through its file association, it works.
- `bridge.open_report` falls back to that (`os.startfile`) when the CLI's start fails with EPERM;
  the run then finds its Desktop as before, by the new pipe showing its project.
- The run's first two attempts stopped after the first pass for this reason, as designed: no
  Desktop, no refinement.
- `PBI_DESKTOP_PATH` in `.env` still names the old version's folder; t2pbi falls back to the Store
  install.

**What happened, in three sessions:**
1. **First pass and the layout stage**, then the Python process killed 30 s into round 1. Spent
   $0.29.
   - The layout agent finished both pages within its budget: the dashboard in 7 calls and 4 looks,
     the tooltip page in 9 calls and 2 looks.
   - The judge found 18 problems.
2. **`--resume`: crash recovery,** then the run until its budget was spent.
   - "Recovered a run cut off in fix_round": the files put back to round 0's commit, the Desktop
     the killed process left closed, round 1 run from its start.
   - Round 1 cost $0.42.
   - The run was under its budget after round 1, so round 2 ran. Round 2 was 31 agent calls and
     1.6 M tokens (96 % cached), $0.80.
   - The run then paused before round 3 at **$1.69 of $1.00**: the overshoot by design (a round
     in progress finishes).
   - The README showed the pause and both ways on.
3. **`--resume --finish`:** no model call. The run ended on round 2, the latest that opens and
   validates, and wrote the handover (25 problems: 6 resolved, 0 errors left).

**Spending:** $1.69 in all, and $0.015 more for the two attempts Desktop blocked.

| Step | Cost |
|---|---|
| Developer agent (two rounds and the round cut off) | $1.08 |
| Layout agent | $0.39 |
| Judge | $0.21 |
| Translator | $0.004 |

**The caching fix holds on sol:**
- the translator read 3,089 of its 3,936 input tokens from the cache (0 % before);
- the judge read its Tableau side on repeat looks (2,186 tokens).

**Seen:**
- **14 retried attempts and no failed call:** the deployment's rate limit, absorbed by the
  client's retries.
- **The live log printed the pause as "FAILED pause: GraphInterrupt".** LangGraph pauses by
  raising it. Now it prints "PAUSED", with the cost by step.
- **The run's README after the last session reports that session only** (its LLM health, its
  time). The spending line covers every session. BACKLOG.

---

## 2026-12-14 — Crash recovery: a run cut off mid-step resumes too

**Why.** A run is saved after every step, but `resume` only answered a pending pause. A run that
died in the middle of a step (a crash, a reboot, closing the terminal, Ctrl+C) had its
checkpoints on disk and no way back. The owner asked for recovery on the same machinery. It also
gives the UI's "stop, close the app, resume later": a stop is just an interrupted run.

**What a crash leaves:**
- the state as of the last finished step, with `next` naming the step that was running;
- the project's files possibly half-written by that step;
- the Desktop gone (a reboot) or orphaned (only Python died);
- the step's model calls paid (`spend.json`) and lost.

**How it works:**
- **`saved_status(out)`** tells the cases apart from `graph.get_state`:
  - **paused:** an interrupt is pending;
  - **interrupted:** `next` isn't empty, with no interrupt;
  - **finished:** nothing is left;
  - **none:** nothing was saved.

  `resume()` answers a pause as before, recovers an interrupted run, and returns a finished one as
  it ended. On an interrupted run it refuses `finish`, and adds any budget before recovering.
- **Recovery is in the graph.** `resume()` starts the saved thread again with one input,
  `{"recover": Recovery(interrupted=<step>)}`. A spike on a three-node graph, with
  `MemorySaver`, showed three things:
  - LangGraph runs from `START` with the saved state;
  - it drops the cut-off task, which isn't run twice;
  - the new conditional edge `route_start` sends the run to `recover`. A new run goes to `ingest`
    as before.
- **`recover` (`graph/nodes.py`):**
  - **Desktop:** it closes the Desktop the run left only if `bridge.instance(pid)` shows this
    run's project open. After a reboot a process id may be another program's.
  - **Files:** it restores the files to `files_at`.
  - **Where it goes on:** the cut-off step. A step that needs Desktop goes through `sync_desktop`
    (the layout stage, the assessment, the judge) or `open_desktop` (`prepare_workspace`).
- **Why a snapshot and not a reset to the last commit.** Between commits, finished steps leave
  uncommitted work: the developer's round and the layout stage are committed only by `reconcile`,
  so the judge sees what changed since the last commit. A reset would throw away work the saved
  state records as done.

  So each step that changes the files records `files_at`:
  - `prepare_workspace`: the baseline;
  - `fix_round` and `fix_layout`: a snapshot;
  - `reconcile`: its commit;
  - `finalize_refine`: a snapshot.

  `Workspace.snapshot()` writes the tracked paths, new files included, through a temporary git
  index (`git stash create` would leave new files out). It makes a commit no branch points to, kept
  under `refs/t2pbi/snapshot`, so HEAD doesn't move. `Workspace.restore` brings the files back to
  it, the way `finalize_refine` returns to a round.
- **A new run in a folder clears its old checkpoints** (`checkpoint.clear`), so it never mixes
  with an earlier run's saved state.
- **The CLI:**
  - **`t2pbi resume <out>`** recovers an interrupted run, and says so.
  - **On Ctrl+C** it prints how to resume and exits 130.
  - **`run_example.py --resume`** handles both kinds of resume.

**Verified offline** (`tests/test_recover.py`, `test_refine_workspace.py`):
- **A crash mid-round** that broke a page and left a stray folder: resumed, the files are as round
  0 left them, the round runs once from its start, and the half-done work never reaches the
  history.
- **A crash in the assessment:** resumed, it closes the Desktop the run left (its own) and opens a
  new one through `sync_desktop`. A process id that isn't the run's Desktop is never closed.
- **A crash in the translator:** resumed, it translates again and writes the project; `finish` on
  it is refused, and resuming a finished run returns it as it ended.
- **Ctrl+C** gives exit 130 and the command to resume.
- **A snapshot** restores changed, new and deleted files without moving HEAD.

---

## 2026-12-14 — A spending budget per run; runs that pause and resume

**Why.** The 9 Dec runs spent A$80 in a day with nothing to stop them. Each step had a limit on
model calls, but nothing limited tokens or money. The owner wants a run to:
1. pause when it has spent its budget;
2. keep all its work;
3. report what it has cost so far;
4. go on when given more, or end.

The same mechanism is the base of the supervisor UI the owner is designing in another session:
stopping, closing the app and resuming later, with a human at a pause point.

**The owner's decisions:**
- **Scope:** the budget, pause and resume, and the cost report, from the CLI. The UI gets its own
  plan.
- **The budget is money,** priced per token type.
- **A round in progress finishes, then the run pauses.** The budget is checked between steps, never
  inside an agent's conversation. A run can overshoot by up to one round and its assessment: one
  developer-agent round was 17 minutes and most of a run's tokens on 9 Dec.
- **An LLM that stops answering pauses the run, resumably,** instead of stopping it. This reverses
  2026-12-08 for runs that can resume.

**What was built:**
- **`observe/budget.py`, `BudgetMeter`:** a callback like the LLM breaker.
  - It prices every answered call by token type (`cost()`; the input price is the cache-write
    price on these deployments, DEVLOG 10 Dec) and adds it up per graph step.
  - After every call it writes `<out>/.t2pbi/spend.json`: the budget and each amount added, and
    the tokens and cost by step.
  - A resumed run goes on from that file, and a UI can read it live.
- **`graph/checkpoint.py`:** a SQLite checkpointer per run (`<out>/.t2pbi/checkpoints.sqlite`, one
  thread).
  - langgraph-checkpoint 4.x warns, and will later refuse, when it reads back types not on its
    allowlist. The allowlist is every class a `MigrationState` field can hold, found by walking
    the state, so a new field needs no list kept by hand.
  - A real run's state (the IRs, problems, rounds) round-trips through it. Tuples come back as
    lists, which the state's validation turns back into tuples.
- **The `pause` node.** It is reached through a `pause` route from five gates:
  - before a repair pass of the translator;
  - after visual mapping when the LLM was lost;
  - before refinement starts;
  - after the layout stage when the LLM was lost;
  - before each round.

  It works out from the state where the run goes on and where it ends if told to finish, closes
  Desktop, and calls `interrupt()` with the cost report. On resume it raises the budget, resets
  the breaker and records the pause (`state.pauses`; the handover lists them).

  A node runs again from its start when resumed (LangGraph's rule), so what comes before
  `interrupt` gives the same answer twice. In a new process the breaker is a new one, so a pause
  that isn't over budget is taken to be the LLM's.
- **Rerunning work:**
  - **On resume, a round rebuilds its own Desktop:** `fix_round` without Desktop only skips the
    engine's DAX check, as it always did, and `sync_desktop` after the round reopens it.
  - **A run paused before refinement resumes through `open_desktop`;** one paused after the
    layout stage resumes through `sync_desktop`.
  - **Nothing is redone:** a pause falls only between steps, after the last round's commit.
- **`migrate()` and `resume()`:** `migrate()` saves when the context is `pausable` and returns
  `MigrationResult.paused`; `resume()` runs the same graph with `Command(resume=...)`. Without a
  checkpointer (tests, offline scoring) nothing pauses: an LLM that stops answering still ends at
  `stop_without_llm`.
- **CLI:**
  - **`--budget`** (default `T2PBI_BUDGET`); a budget without prices is refused.
  - **A paused run** prints its cost by step and how to go on, and exits **3**.
  - **`t2pbi resume <out> --add-budget N | --finish`**, with the run's settings rebuilt from
    `<out>/.t2pbi/run.json`.
  - **`scripts/run_example.py`** takes `--budget` and `--resume <run> --add-budget N | --finish`.
    The README there shows a pause and the spending of every session.
- **Prices:** `.env` now holds GPT-6.2 Sol's in USD:
  - input 2.50: the 30-minute cache-write price, since this deployment bills all uncached input
    as cache writes;
  - cached input 0.10;
  - output 10.00.

  They come from Microsoft's PTU sizing page, which gives each token type as a multiple of the
  input price (cached 0.05×, cache write 1.25×, output 5×), and the $2.00 input listing.
  `T2PBI_PRICE_CURRENCY` labels the reports.

**Verified offline** (`tests/test_pause.py`, `test_cli.py`, `test_graph.py`):
- **A budget pause:**
  - A $0.50 budget pauses before round 2, after round 1 spent $1.
  - Resumed with $5 more, only round 2 runs, in a Desktop opened again.
  - Told to finish, the run ends on its latest sound round with the handover written.
- **An LLM-lost pause:**
  - The run pauses in the first pass, before writing a project, saved to SQLite.
  - Resumed with a model that answers, it writes the project.
  - Without a checkpointer it still stops.
- **The meter:** its total and budget carry across sessions.
- **The CLI:** it pauses with exit 3, and a budget without prices is refused.

**Not yet verified with the real model**: a budgeted run on sol, resumed from a new terminal.

---

## 2026-12-10 — What Azure bills and caches; prompts built for it; GPT-sol instead of GPT-astra

**What happened.** The 9 Dec runs used up the owner's Azure credits. Azure's breakdown by meter for
that day, against the tokens our recorder counted:

| Meter (GPT-astra, short context, Global) | Our tokens × the price | The bill |
|---|---|---|
| Cache writes (`Cd Wr`, 15.07 per 1M) | A$53.74 | A$53.24 |
| Output (`Opt`, 60.28) | A$21.06 | A$20.95 |
| Cached input (`Cd Inp`, 0.61) | A$5.52 | A$5.41 |

- **There is no plain input meter.** Every input token not read from the cache is billed as a
  cache write, 25 % above the input price (12.06). Prices are in AUD.
- **By step:**
  - **the translator, A$38:** of that, web traffic A$35, from 232 calls, 2.2 M tokens, none read
    from the cache;
  - **the developer agent, A$27:** about 90 % of its input read from the cache;
  - **the judge, A$12:** none read from the cache;
  - **the layout test run, A$3.**
- **The rest of the day's A$123:** GPT-luna A$20.75 (the Book1 runs and the stopped HR run), a sol
  deployment A$3.80, and Logic Apps "Consumption" meters A$17.37, which aren't this project.

**What the cache reuses**, from the Phoenix traces of the GPT-luna runs (7 Dec), the last ones
traced:
- **Developer agent:** every call read exactly the previous call's whole prompt minus 3 tokens (78
  of 80). The first call of a new round read the agent's 14 tools plus its instructions (2,658 or
  2,704 tokens).
- **Translator and judge** (no tools): read only when a whole earlier prompt repeated exactly,
  e.g. the same calculation in a later run (1,028 of 1,031 tokens; a judge page, 4,002 of 4,005).
  Never a beginning shared with a different prompt: not the 128-token steps OpenAI's caching reads
  in.

So the cache reuses whole earlier prompts and the instructions at a request's start. Whether
every message end is a cache point can't be told from these traces.

**The translator's prompt was built against it.** It sent its instructions (about 700 tokens, too
few to cache), then one message with the model schema and the calculation. The schema (about 9,500
tokens on web traffic) was never a cached start, so every call paid for it at the cache-write
rate.

**Changed:**
- **Translator:** the schema goes in the system message, after the instructions. Instructions plus
  schema are the same start for every field of a pass, and for its repairs; the two kinds of
  instructions (measure, row-level column) are two starts.
- **Judge:** the Tableau side (its images, facts and element ids) is a message of its own, before the
  Power BI page and what is known. If every message end is a cache point, a later look at a page
  reads it from the cache; if not, it costs what it did.

On web traffic the translator should fall from about A$35 to about A$5 at GPT-astra's prices.

**The owner's decisions:**
- **GPT-sol (deployment `gpt-6.2-sol`) replaces GPT-astra:** very capable, about a quarter of the
  price. Reasoning effort stays high.
- **A smaller model for the translator: not now.** With the cache working it costs about A$1 a run
  on sol, and a weaker translator's wrong-but-valid DAX would surface later as developer-agent
  work, which costs more (BACKLOG).

**Not verified yet**: the token budget ran out, so no call could be made. The next run must show:
- that sol takes tools with a reasoning effort on the Responses API, and reads images;
- the translator's cached share (0 % before);
- the judge's cached tokens on a repeat look.

**Also found**: `tests/test_translator.py::test_live_translation_smoke` calls Azure whenever `.env`
configures it, so every full test run spends tokens; it failed once the quota was gone.

---

## 2026-12-09 — A layout stage: every visual visible and readable, before the judge looks

**The problem**, from the first GPT-astra runs on HR attrition: content that is present but
can't be seen, and the judge calling it missing. Three of its five S1 "missing" findings on `viz`
were tables 28 px tall that drew a header and no row; 13 findings were readability (ellipsized
donut values, survey tables showing scrollbars, slicers showing only their heading, a date card
cut at its edges). Rated S1, they took the agent's first slots, and the ledger and handover sent
a developer looking for absent content. Code alone can't find all of it: what Desktop decides as
it draws (an axis label cut, a value ellipsized) only the drawn page shows.

**The owner's decisions:**
- A layout stage: a node, `fix_layout`, with an agent focused on layout only, that looks at the
  page as Desktop draws it. Deterministic layout checks are its compass and its gate; looks at the
  drawn page (the page and close-ups of visuals) are its eyes.
- Its goal is Tableau's arrangement with every visible visual readable, not "good use of space": a
  bigger canvas adds no room on screen (Desktop fits the page to the window). It never unhides
  what Tableau hides. It edits positions, sizes, stacking and formatting; never types, fields or
  annotations. Its leftovers are problems on the list (source `layout`).
- It runs only with `--refine`, before each assessment, on the pages changed since it last looked
  (every page the first time): a conditional edge after `prepare_workspace` and after
  `sync_desktop`.
- The first pass keeps Tableau's size: a fixed-size dashboard's page is the dashboard's size.
- The judge: told which visuals are shown and have data; "missing" means no counterpart or no
  data; a code safety net relabels the rest; readability is the layout stage's.

**What was built:**
- **First pass** (`mapping/visual_mapper.py`). A dashboard with a size gets a page of that size (a
  range: its largest; automatic: 1920 × 1080 as before); the grid maps onto it and text keeps its
  size. HR's 1450 × 950 had been stretched 1.32× across and 1.14× down. A zone wholly outside the
  grid is hidden (HR's "Avg. Satisfaction Score" at x = 103310, web traffic's viz-in-tooltip bar,
  spend_analytics' download sheets). The collapsed-zone rule is now in grid units (under 100):
  "under 2 px" moved with the page size. In the corpus both rules classify every zone as before
  (collapsed 0–83; the next smallest, 182 and 414, are parked off the grid; then 769). Visuals
  stack in the zones' order (`z` = 1000 × index): every visual had z = 0, so overlaps were left to
  Desktop, and a resized table drew under its neighbour in the spike.
- **Layout checks** (`refine/layout.py`), in every assessment and in the developer's
  `check_issues`: `off-page` (S1 if less than half shows, else S3), `zero-size` (S1), `too-small`
  for its type (S2; a table its header and up to 3 rows, sized by its data when known), `overlap`
  (S3, only beyond the first pass's own overlap: floating layouts overlap on purpose). On HR's
  first pass they flag the five survey tables (49 px; they need 98, or 54 for one row), the header
  tables and slicers (25–27 px) and the date card (30 px); no overlap, by construction.
- **Data counts**: `data_facts`' queries already counted each visual's non-blank groups; now kept
  (`state.data_counts`), for the table check and the judge's "has data".
- **A look** (`desktop/look.py`): the report reloaded when its files changed since Desktop read
  them (never right after an open), the page captured at scale 2, the page cut from the capture
  and close-ups of visuals by their positions.
- **The layout agent** (`refine/layout_agent.py`): one `create_agent` conversation per page due,
  its tools guarded to layout (a write that changes the type, query, fields, text, title text,
  name, annotations or hidden flag is refused); `leave(visual, aspect, severity, why)` records a
  leftover under a key code builds (`<page>::layout-left: visual '<sheet>' <aspect>`, aspects
  too-small, clipped, overlap, unreadable-text, needs-other-type; S2–S4). 30 model calls and 5
  looks per page. `run_agent` takes a system prompt and middleware.
- **The graph**: `prepare_workspace` → [layout] `fix_layout` | [measure] `assess`;
  `sync_desktop` → [layout] | [measure] | [lost]; `fix_layout` → [measure] | [reopen]
  (its final reload failed) | [llm_lost]. State: `layout_seen` (a hash of each page's files),
  `layout_findings`, `layout_looked`, `layout_round`, `layout_reference` (the first pass's boxes),
  `desktop_stale`, `data_counts`. Recursion limit 36 + 2T + 7R.
- **The judge** is told, per element, whether its visual is shown, has data and fails a layout
  check; "missing" is no counterpart or no data. `relabel_missing` makes "missing" on a visual
  that is shown and has data "readability" (S2 at most), and `drop_covered` drops readability on a
  page the layout stage looked at this time, or one a layout check measures. Both recorded in the
  judgement's `dropped`.
- **The developer agent** is told layout is the layout agent's: it takes a layout problem only
  for a type or fields change (`needs-other-type`), or one it caused; otherwise SKIPPED.

**Measured in a spike** (the real deployment, a real Desktop on a copy of HR):
- **Pictures mid-conversation.** A tool's answer can't carry images on Chat Completions, and on
  the Responses API langchain-openai sends them as `input_image` inside the function output, which
  Azure's support for is unknown. A middleware that adds a user message with the pictures after
  the tool's answer works: the model read 882 and 732 from a donut's close-up. On Chat Completions
  this deployment refuses tools with a reasoning effort at all (the developer agent's constraint
  too). The pictures are added to the conversation once (`before_model`), so later calls carry
  them as the cached beginning, rather than re-sending them uncached each call.
- **Reload and capture**: a reload takes about 3.5 s, keeps the data and applies a resized visual;
  a capture about 5 s; three in a row, stable. Scale 2 is twice the pixels of the same window,
  text sharp in a close-up, in the same time.
- **Where the page is in a capture**: the canvas ends at the Filters pane's 1 px grey border (2 px
  at scale 2); `FitToPage` scales to fit and centres (1920 × 1080 in 1316 × 802: 0.685, 31 px
  down), `ActualSize` centres at its size. Exact on the captures.
- **Tooltip pages capture** (ActualSize, centred), so they could be looked at; they have no
  screenshots in the corpus, so the stage's scope (pages with screenshots) leaves them out.

**A review of the plan found a bug before it was written**: the judge's rule for which pages to
look at again is "changed since the last commit" (`workspace.changed`), and `model_errors` and
`finalize_refine` read the same. A layout commit would have swept the developer's uncommitted
round into it, and the judge would never have looked at the developer's work. So `fix_layout`
commits nothing; `reconcile` commits every round, round 0 included (`Round 0: layout of the first
pass`, when the stage changed anything; else the baseline). The review also caught leftovers that
would have come back stale (`layout_round`), a key namespace shared by hard and soft layout
problems (`layout:` and `layout-left:`), and data counts arriving after the stage that needs them
(`fix_layout` queries its own pages).

**Corpus check of the sizes**: 25 dashboards are fixed-size, 4 automatic (Book1, australian_skills,
sales_pipeline, sales_summary), superstore_analysis a range. The 2550–2900 px "vscroll" sizes in
superstore_business and Book1 belong to phone layouts, which the parser never reads.

**Verified**: the tests (`test_layout`, `test_look`, `test_layout_agent`; the graph's: the stage
before each assessment on the pages changed, never committing, its leftovers carried and resolved,
one reload; the routes; the judge's relabel and coverage), ruff; the first-pass snapshot on the
tracked samples changes only `z` (none has a fixed size); the local corpus scores the same
(2895/3249 derived, 826 validator errors) before and after.

**A first real run, round 0 only** (HR attrition, GPT-astra at high effort, a real Desktop, the
layout budget cut to 14 calls to keep it short):
- The chain works: the page drawn and reloaded, three looks, 62 saves, all validated, two writes
  refused for changing a query. It ran out of its 14 calls, so it counted as not looked at (its
  leftovers dropped, the judge's readability kept), as designed. 930 s, 802k tokens (86 %
  cached): about 55k per call, the brief's pictures and the visuals' files.
- Before and after: the donuts show their values instead of "1…", the Job Role table all its
  rows, the survey tables their rows instead of scrollbars, the slicers and the date card can be
  read; Tableau's arrangement is kept.
- **It showed the judge calling 9 sheets Tableau doesn't show "missing", S1**: the trends a
  toggle swaps out, the "(A)" survey variants, the parked tooltip sheet ("hidden with no switch to
  show it"). The toggle is a mapping gap (BACKLOG, "Sheet swaps"), not missing content, and it
  took 9 of the judge's 10 S1 slots. A zone now says itself whether it is shown when the
  dashboard opens (`TableauDashboardZone.collapsed`, `.off_dashboard`, `.shown`: the first pass's
  rules, moved to the IR); the judge's elements (`facts.zone_ids`) are only those, and the facts
  name the others apart (`sheets_on_it_not_shown_when_it_opens`). The first-pass output is
  unchanged.

---

## 2026-12-09 — Organised test runs: a folder per run, a handover, a ledger, costs; every LLM failure shown

**The question** (the owner's): the next test runs (HR attrition and web traffic, from
`samples/local/`, with their screenshots) should leave, per run, everything needed to judge the
accelerator afterwards: the build before and after refinement; every problem found, where it is,
whether, when and how it was addressed, and the attempts; a brief a developer could finish the
work from; and what the run took: time per phase, agent against judge, model and tool calls,
tokens, a cost estimate. On a stronger model: GPT-astra.

**The owner's decisions:**
- **GPT-astra** (deployment `gpt-6.2-astra`, the same Azure resource), **reasoning effort high**
  for every call; tokens only for the cost until prices are known.
- **Every LLM failure must be visible**: "I am doing this testing to see how well and accurate
  this pipeline is, so if it happens to fail to use the LLM I need to know." The stop rule stays
  (2 calls in a row with no answer); everything short of it is now listed, never silent.

**What was built:**
- **Settings:** `T2PBI_AZURE_OPENAI_REASONING_EFFORT` (low, medium, high; empty = the model's
  default), passed as `reasoning_effort`; `T2PBI_PRICE_INPUT`, `_CACHED_INPUT`, `_OUTPUT`
  (US dollars per 1M tokens) for the estimate. `.env`: GPT-astra, effort high, 300 s per attempt
  (GPT-luna's judge already took 85 s of 120). Its test call answered in 3.3 s.
- **Every LLM failure shown** (`llm/events.py`, `observe/recorder.py`):
  - an answer a step couldn't use is a LangChain custom event, `report_unusable(where, why)`:
    the translator (a calculation left `BLANK()`), the visual router, the judge (a page not
    judged; items of its answer dropped), the agent (a run that ended early);
  - **the visual router hid its failures** (BACKLOG): a failed call, no JSON or a rejected choice
    fell back to the rules without a word. Now the decision carries why (`llm_unused`) and the
    mapper reports a WARNING per sheet;
  - the OpenAI client retries a timeout, a 429 or a 5xx inside one call, and no callback sees
    it: the recorder listens to the client's own log (`openai._base_client`: "Encountered …",
    then "Retrying request … (retry i of n)") while a run lasts;
  - the live log prints each (`! LLM: <where>: <why>`); the recorder lists them with failed
    calls and invalid tool calls; a run's README opens with the LLM health box.
- **The agent's account, kept**: `fix_round` writes `round_said` (FIXED / TRIED / SKIPPED and what
  it said, per target); `reconcile` keeps it on the round (`RoundOutcome.said`) with the files the
  round's commit changed (`.changed`).
- **A graph node, `write_handover`**, at the end of every run that opened Desktop:
  `handover.md` (refine.handover: what each page is for, the Tableau sheets and the Power BI
  visuals, the data, the model with its untranslated calculations marked, what's still open and
  why, each round, the first pass's gaps) and the problem ledger, `problems.csv` / `.json`
  (refine.ledger: one row per problem, from where it is to how it was addressed and why not).
  Deterministic: no model call.
- **`RunRecorder`** (`observe/recorder.py`): each step's time and phase (first pass, first
  assessment, round k, end), each model call by run id (not "the latest step": the judge calls
  two at a time), each tool call by name; `summary()` with the time per phase and per kind of
  work, tokens by kind per step and phase, tools by name, the cost when priced, the LLM health.
- **`scripts/run_example.py <example> …`**: `out/<example>/<YYYY-MM-DD_HHMM>_<id>/` with
  `README.md`, `handover.md`, `problems.*`, `costs.md`, `run_stats.json`, `live.log`,
  `report.json`, `builds/first-pass` and `builds/refined` (exported from the project's first and
  last commits, `Workspace.export`), and `project/`. Packaged data: both examples carry Hyper
  extracts, exported to CSV in `project/data`, which both builds read by absolute path.

**Verified offline:** the tests (a run whose first call times out and whose translator gets empty
answers goes on, and the recorder, the live log and the console box each show the timeout and the
four calculations left `BLANK()`; the router's WARNING per sheet; the brief and the ledger from an
offline Book1 refinement; the builds' export). The first pass is unchanged (snapshot: IDENTICAL).

**The real runs** (`scripts/run_example.py hr_attrition web_traffic`, GPT-astra at high effort,
5 rounds; `out/hr_attrition/2026-12-09_1231_113a62`, `out/web_traffic/2026-12-09_1348_38b3e7`):

| | HR attrition | Web traffic |
|---|---|---|
| Time | 1 h 16 min | 1 h 14 min |
| First pass | 3 min 33 s | 19 min 26 s (the translator: 232 calls, 17 min 36 s) |
| Model calls, tokens | 132; 5.29 M (86 % cached) | 309; 6.74 M (58 % cached) |
| Time by work | agent 65 %, judge 16 %, Desktop and measuring 16 % | agent 44 %, translator 24 %, judge 14 %, Desktop and measuring 17 % |
| Problems found | 97 (76 at the start) | 188 (174 at the start) |
| Resolved at the end | 33; 19 of the 22 targeted | 22; 13 of the 16 targeted |
| Still open | 64 (S1: 2), 61 never targeted | 166 (S1: 57), 163 never targeted |
| Calculations left untranslated | 0 | 0 |
| LLM health | 2 failed calls, 13 retried attempts: all 429 (the deployment's token rate limit); the agent's runs in rounds 2 and 3 ended early | 0 failed, 60 retried attempts: all 429, mostly the translator's |

- **What the agent targets, it mostly fixes** (19 of 22, 13 of 16); **the budget is what limits
  the run**: 5 rounds of 5 problems reach at most 25 problems of 97 and 188.
- **The 429s are the deployment's quota**, not an outage: a round's conversation is resent at
  every call (a cached token still counts against the rate), and the translator sends its calls
  in quick succession. Two 429s in a row after the client's retries would stop the run.
- **Resolved without the agent's word**: 21 of HR's 33, because the two cut-off rounds sent no
  report and fixes resolve other problems along the way.
- **The judge can't see interactions**: web traffic's LinkedIn and Twitter links and a
  viz-in-tooltip were reported fixed by the agent, still "missing" to the judge, and set aside.
- **Layout**: on HR's dashboard, three of the judge's S1 "missing" findings were visuals that exist
  and render blank because they are too small (tables 28 px tall), and ten visuals are 0–1 px wide
  (charts Tableau swaps in with toggle buttons). Under discussion with the owner (a layout stage).
- Both builds open with the workbooks' data: HR's two extract tables (1,470 and 4 rows) and web
  traffic's (259,342 rows) were exported to CSV.

## 2026-12-09 — Rounds aren't scored; the project ends on the latest build

**The question.** With the per-element judge, both real Book1 runs ended on round 0, the agent's
work undone (the next entry). The judge finds differences on each look that the last one didn't,
mostly ones that were always there, so a later round scored worse for what was only seen late.
Comparing rounds by score compared how much each look happened to see.

**The owner's decisions:**
- **No score.** Rounds aren't scored or compared. A newly found problem can't be told apart from a
  regression by the list alone, and is usually one that was always there.
- **5 rounds** (`max_rounds`, was 7), a fixed budget; the other stops stay.
- **The project ends on the latest build**, on the assumption that each round improves it, **as
  long as it opens and validates** (the owner's choice among three): the latest round Desktop
  opened with no S0 problem open after it. A project that opens beats a broken one. If no round
  qualifies, the latest round.
- **One judge look per page.** Several looks, or a thorough first look, aren't needed.
- **The judge before the first round** stays as it was: the first assessment judges every page with
  a screenshot, and round 1's brief carries those findings, ranked with the rest, and both
  pictures of each target page.
- **Real test runs use `samples/local/hr_attrition`**, a 29-visual dashboard, not Book1.

**What changed:**
- `refine/problems.py`: `WEIGHTS`, `score()`, `RoundOutcome.score` and `best_round` are gone;
  `final_round` picks the round to end on.
- `finalize_refine` ends on `final_round` (state field `final_round`, was `best_round`). It
  restores only when the last round can't be kept: a later round that doesn't open or validate
  ("Final: round k, the latest that opens and validates (round m doesn't)"), or a round that
  couldn't be assessed (Desktop lost after it). The report gives each round's resolved, new and
  open counts instead of a score.
- Severity still ranks what the agent gets, and reconcile still tracks resolved, still open, new
  and set aside. The judge's 0–10 page score stays, as information.
- What this gives up: a round that makes a page worse without breaking it (fields dropped, another
  chart type) is kept, its damage visible only as new problems in the report (BACKLOG 4.7).

## 2026-12-09 — The visual judge reviews each element, with the page's context

**The question** (the owner's): the judge was one call per page that saw only pixels, the user's
Tableau screenshots and Desktop's capture, and filled a fixed rubric of six criteria. On a
workbook whose structural checks pass it is where the agent's work comes from (on Book1, every
problem). Could a judge that also has the Tableau IR and the PBIR understand what a page is for,
go through every element of it, and find the real gaps?

**What was wrong with the old one, from the record:**
- It guessed what it could have read: it called Book1's daily area charts "monthly" from Power
  BI's axis labels (2026-11-26).
- Its findings were per page and criterion: a dashboard's `chart_type` covered every visual on
  it, so fixing one of three counted as nothing (BACKLOG 4.7).
- A regression hid under an existing key with new wording: the broken map kept `judge:fields`.
- The agent had the context (Tableau facts, the page's files, both pictures) and measured
  nothing; the judge measured, with none of it.

**The owner's decisions:**
- **No labelled evaluation set.** Verified by real runs and automatic checks.
- **The judge rates each finding's severity** on the code's scale, S1 to S4. S0 stays code's: the
  project doesn't open or validate.
- **Its findings weigh like every other problem**: no change to the score, `best_round` or the
  weights.
- **Independent of the agent.** It runs in the assessment after the agent's round, never inside
  its conversation, and sees the project the agent left, never what the agent said.
- **A finding still there gets the more severe of its two ratings**, so a problem the agent made
  worse shows in the score (I had proposed keeping the old rating, for a steadier score).

**The design: what makes free-form findings usable by `reconcile`,** which matches problems only
by key:
- **Code names the elements.** The judge reports against a closed list built from the Tableau
  workbook, which never changes: a dashboard's sheets, filter cards and text objects
  (`sheet '<name>'`, `filter '<field>'`, `text '<first words>'`), each shown with the Power BI
  visual matched to it as the checks match them (the `t2pbi.sheet` annotation, else the title; a
  slicer by its field; a text box by its text). A worksheet's page is one element, `page`, so a
  difference can't move between two names for the same thing. Anything else is `page`.
- **A closed list of aspects** (missing, chart_type, fields, date_level, values, colour, sort,
  filters, axis, labels, title, layout, readability, extra), the first that applies.
- **Code builds the key**: `"<page>::judge: <element> <aspect>"`. It keeps the
  `"<page>::judge:"` prefix that an unmeasured page is carried over by.
- **The judge gets its earlier findings back by key**, to confirm or clear one by one, instead of
  finding everything afresh. One it doesn't answer is carried over (its exact key in
  `unmeasured`), not resolved.
- **A finding an exact check already measures is dropped**: a failing `visual-type`, `fields[…]`,
  `sort`, `title`, `slicer[…]`, `contains[…]` or data fact on the same element. It is given those
  checks too, as "already on the list".
- **It states the page's intent** (what question the Tableau page answers), reviews every element
  against it, and rates by purpose: a difference that defeats what an element is for is at least
  S2. The intent goes to the agent's evidence and back to the judge next time.

**What was built:**
- `refine/judge.py`: the inventory, the prompt (a fixed system prompt of about 1,100 tokens, then
  the Tableau side, then the Power BI page, then what is known, so a provider can reuse a cached
  start), the answer read item by item (an unusable item is dropped and listed, only an answer
  with no JSON or no score leaves the page unjudged), `drop_covered`, and two pages judged at a
  time (`ContextThreadPoolExecutor`, so the live log and the LLM breaker see each call).
- `refine/facts.py`: `tableau_facts` moved out of `agent.py` and extended (filters, every
  encoding with its palette, measure colours, the mark label, dual axes; for a dashboard every
  sheet shown, its text and its layout in %). The agent gets them too.
- **A graph node of its own, `judge_pages`**, after `assess`, which now only captures (`shots`).
  Its model calls and tokens show on its own line in the live log.
- `ReportFiles.overview` gives each visual's position and the page's size; the project reader
  reads them, and a text box's text.
- The whole judgement of each page goes to `<out>/.refine/judge/round-<k>/<page id>.json`.
- `problems.findings` no longer takes the judge; `judge_problems` builds its problems at the
  severity it gave. Copied problems of pages not judged again keep their severity.

**Left out of this version** (BACKLOG 4.7, "The judge's follow-ups"): crops of each visual, the
Bridge's `--scale 2`, and moving the corpus scorer (`scripts/fidelity.py`) off the old judge.

**Verified offline.** 614 tests, ruff. The first pass is unchanged (`snapshot_outputs.py`
compare: IDENTICAL). Book1's dashboard inventory: its four sheets and two of its three filter
cards matched to their visuals; the third, on the measure profit ratio, has no slicer, as the
first pass makes none for a card on a measure. Its prompt: about 3,000 tokens of text before the
images.

**The first real run, and a bug it found.** Book1, `--refine --reference-images
samples/Book1/screenshots`, real Desktop and Azure OpenAI, the 7-round budget:
- **What the judge found at the start**, 9 problems, one per element and aspect, each with a
  concrete note: the dashboard's profit-ratio filter card has no counterpart (S1), the map draws
  bubbles where Tableau fills areas (S2), the KPI table's values and labels, the Order Date
  filter's range; on the tooltip page its colour, labels and axis (S4).
- **Every round said "0 resolved, N new, 0 of its targets still open"**, and the score rose from
  49 to 93; the project ended on round 0, the agent's work all undone.
- **The cause was mine.** The prompt listed each earlier finding as `- <key> (severity 2): <note>`,
  and the judge answered with the whole line, or the key and the severity, as the "key". Matched
  exactly, all 91 answers over the run were dropped as "not one of its earlier findings", so every
  earlier finding was carried over unanswered, never resolved, and every new one added to them.
  The record showed it: the dropped list held the answers, and the unanswered list everything.
- **The fix:** earlier findings are numbered (E1, E2, ...) and answered by that reference; an
  answer is also matched by the key, or the key echoed with the rest of its line. Replayed on the
  run's records, all 91 dropped answers now match. The record now keeps the judge's answer as it
  gave it, and the references it was given.

**What the judge costs, measured on that run** (13 judge calls over 7 assessments):
- A call is 8,000 to 8,200 tokens in for Book1's dashboard (6,000 to 7,000 for the tooltip page),
  4,700 to 6,500 out, of which 2,000 to 5,300 reasoning. About 118,000 tokens over the run,
  against 2.46 million for the agent's 7 rounds: about 5 %.
- **Nothing came from the cache**: two calls start together, and the next assessment comes 5 to
  8 minutes later, past the cache's life. The agent's input was 89 to 95 % cached.
- `judge_pages` took 52 to 85 s, two pages in parallel or one alone; the slowest single call about
  85 s, against the 120 s limit per attempt. A larger dashboard may come near it (BACKLOG).

**The second real run, with the fix** (same command): the loop works, and shows what's left.
- **Every earlier finding was answered** in every round (none carried over unanswered), each by
  its reference, at the severity it had: no rating drifted. Rounds resolved 1 to 3 problems each,
  targets still open were counted, and 2 problems were set aside after two rounds without success.
- **The score still never beat the start**: 38 → 55 → 45 → 49 → 78 → 76 → 276 → 99, so the run
  ended on round 0 again. Two causes:
  - **The judge keeps finding more.** Each look at a page brought 1 to 3 findings it hadn't made
    before, most on elements the round didn't touch: round 7 first noticed that Sales by segment
    and Sales by Category use two blues where Tableau uses blue and orange, true from the start.
    Round 0's score counts only what the first look happened to see, so later rounds are measured
    against a smaller list than they are scored on.
  - **A real regression**: round 6 saved the KPI visual with two validator errors (S0, +200), and
    Desktop's screenshot then failed ("Print metadata is not available"), so neither page was
    judged. Round 7 fixed them. The agent's saves had been refused for passing `annotations` as
    an argument of its own, the 2026-12-07 trap.
- **How much one look varies,** measured: the same dashboard capture (round 7, its files at that
  commit) judged three times with no earlier findings gave 7, 10 and 8 findings, scores 6, 4 and
  4. Only 4 of the 11 keys found were in all three looks (36 %), and 2 of those 4 had the same
  rating each time; one difference moved between aspects (the profit-ratio filter card: "filters"
  S3 once, "missing" S1 twice).
- **Cost**: the agent's rounds were 269 k to 884 k tokens (3.4 M in all), the judge's 12 k to
  20 k a page, about 122 k in all; `judge_pages` 37 to 62 s.

So the judge's findings are specific and its earlier findings stay stable, but what a single look
adds is about one third repeatable. Comparing rounds by score then compares how much each look
happened to see. Left for the owner (BACKLOG 4.7, "Rounds aren't compared on the same list").

## 2026-12-08 — Refinement runs on a fixed budget of rounds

**The owner's decision.** Refinement no longer stops after a round that doesn't improve the
score. It runs while there are problems the agent can work on, up to `max_rounds`, now 7 (was 5).
The other stops are unchanged: Desktop can't be used, or the LLM stops answering. `best_round` is
unchanged too: the project ends on the lowest-scoring round Desktop opened, ties to the later one.
*(Superseded 2026-12-09: no score, 5 rounds, the project ends on the latest build that opens and
validates.)*

**Why.** It came up while planning a richer visual judge (BACKLOG 4.7). The judge looks again at
every page a round changed, and a judge that reviews each element of a page can find more there
than it did before, unrelated to what the round fixed. A round that fixed its five problems
could then score the same or worse, and the old rule would stop the run on it. The fixes would
also be thrown away, since `best_round` would pick an earlier round. With a fixed budget, the
following rounds get the chance to work on what was found, and `best_round` still keeps the
project from ending on a worse round.

**What it costs.** A run that would have stopped after a flat round now goes on while actionable
problems remain: up to 7 rounds of the agent (82–414 k tokens each in the 2026-12-07 runs), a
Desktop reopen and a new assessment.

**Changed:** `nodes.route_rounds` lost its score comparison; `MigrationContext.max_rounds` is 7.
The test of a regressing round now ends on its one-round budget instead of on the flat score.

## 2026-12-08 — An LLM that stops answering stops the run

**The question** (the owner's): what happens if the LLM isn't available and keeps not answering?
With the time limit (the next entry), each call failed after about 6 minutes, and every step
degraded and moved on. Nothing noticed that *every* call was failing:
- Book1 would have taken about 80 minutes (8 translator calls, 2 judge calls, an agent call,
  the judge again), and a workbook with 50 calculated fields about 10 hours in the translator
  alone;
- it would have ended with a project of `BLANK()` measures and dozens of
  `OpenAITimeoutError: Request timed out.` lines, no single line naming the cause;
- and it would have exited 1, like a run with ordinary problems.

**The owner's decisions:**
- **Fail loudly.** An LLM that isn't available is treated like one that isn't configured: a stop,
  exit 2 ("t2pbi couldn't do its work"). An unusable *answer* still only degrades its step, as
  decided on 2026-12-01: that is a judgement about one calculation or one sheet, while no answer
  says nothing about the workbook and would fail every step after it the same way.
- **In the first pass,** stop with no project written: a project whose every LLM step failed
  isn't a migration.
- **In refinement,** stop and end on the best round so far: the first-pass project is already
  written and proven in Desktop, as when Desktop is lost.
- **The trip:** 2 calls in a row with no answer.
- **A check before starting:** one tiny call per run.

**What was built:**
- **`llm/breaker.LLMBreaker`, a LangChain callback handler.** It covers every caller (the
  translator, the visual router, the judge, the agent) with none of them changing:
  - `migrate()` passes the run's callbacks to the graph, and every model call in every node
    reports to them (`graph.run_config`, which the tests use too).
  - It counts calls in a row that got no answer, and an answer resets the count.
  - Once tripped, its `on_chat_model_start` raises `LLMUnavailable`. With `raise_error = True`,
    LangChain lets that stop the call before the model is reached (checked, through `bind` too,
    which the agent uses). So no later call waits; each fails at once, and its step's usual
    failure path runs.
  - It comes first among the callbacks, so the live log doesn't print a blocked call as a
    model call.
- **"No answer" is LangChain's own classification** (`langchain_core.exceptions`), which
  langchain-openai raises:
  - timeout, connection, 401, 403, 404 (a missing deployment), and 429 or 5xx after the client's
    retries;
  - plus azure-identity's `ClientAuthenticationError` (a failed Entra ID sign-in).
  - An invalid request (400) or a context overflow is an answer, and resets the count.
  - These types are provider-neutral, and test fakes can raise them without OpenAI's internals.
- **The graph.** Three routers take `llm_lost`, all to `stop_without_llm`:
  - `route_after_expression_validation`;
  - `route_after_visuals` (`map_visuals` → `assemble` was a plain edge);
  - `route_rounds`, which checks it first, after `reconcile` has committed the round. A round
    whose agent lost the LLM is still measured by everything but the judge before the run stops.

  `stop_without_llm` records why, as the run's ERROR (stage `llm`), and sets `llm_stopped`. It
  then routes `end` (no project yet) or `finalize` → `finalize_refine`. `finalize_refine` also
  records the stop if the breaker tripped on the way to another end (Desktop lost after the agent
  lost the LLM).
- **`MigrationResult.stopped`.** `pbip_path` is None when the first pass stopped.
- **The CLI:**
  - `check_available` runs after the "configured" check. A silent service takes the full limit
    (about 6 minutes) to fail it; a wrong endpoint, key or deployment fails in seconds.
  - After `migrate()`, a stopped run prints the reason to stderr, still writes `--report`, and
    returns 2.
  - `scripts/fidelity.py` does the same.
- **LangChain logs a warning for every exception a callback raises.** A logging filter drops the
  breaker's own warning, so the run's stop says it once.

**Changed from the plan: refinement's stop goes through the same node.** The plan sent
`reconcile`'s `llm_lost` straight to `finalize_refine`. But `get_graph()` keeps **one edge per
source and target**, so two routes to one node draw as one: `llm_lost` vanished behind `done`,
from the drawn graph, the README's mermaid and the architecture page's test. Routing through
`stop_without_llm` gives every route its own edge, and puts the recording in one place. A route
to a node another route already reaches can't be drawn; that's worth remembering for the next
one.

**A known edge:** the count is in calls, and each call has already been tried 3 times. A
sustained 5xx burst lasting a few seconds could still trip it. That was accepted: the owner chose
loud over lenient.

**Verified:**
- **Tests:**
  - the classification;
  - the breaker over a real `BaseChatModel`: 2 failures trip it; an answer or a 400 in between
    doesn't; a tripped call never reaches the model; no warning is logged for it;
  - the graph:
    - a first pass with a silent model visits `translate_expressions`, `validate_expressions`
      and `stop_without_llm`; the model is reached exactly 2 times, and no `.pbip` is written;
    - in refinement, the agent's lost call ends on the best round with one ERROR, and Desktop is
      closed;
  - the CLI: the refused test call, and a run stopped in the translator (exit 2; the report
    still written).
- **The first pass's output:** `scripts/snapshot_outputs.py` IDENTICAL before and after (12 runs).
- **The real CLI against a local endpoint** (environment variables over `.env`; 1 s limit):
  - **Answers the test call, then nothing:**
    - the translator's 2 calls made 6 attempts and timed out;
    - the live log printed "model call failed" twice;
    - Book1's other 2 fields never reached the server;
    - the run went through `stop_without_llm` and exited 2 after 15 s, with no project and the
      report written.
  - **Never answers:** the test call failed after 3 attempts, and the run exited 2 after 11 s,
    with nothing written.

---

## 2026-12-08 — Model calls get a time limit

**The problem.** A Book1 refinement sat on the agent's 8th model call of round 1 for over 3 hours
(the next entry). Its only open connection was to the Azure OpenAI endpoint, with no Bridge or MCP
process running, and its Desktop stayed open. `build_chat_model` set no timeout, and
`AzureChatOpenAI` defaults to `timeout=None`. The OpenAI client takes an explicit `None` as "no
limit" (its own default, when nothing is passed, is 600 s). So one request Azure never answered
stopped the run for good.

**What was decided:**
- **Each attempt waits at most `T2PBI_AZURE_OPENAI_TIMEOUT` seconds, default 120.** The
  default comes from 116 real calls in the 7 Dec runs (Phoenix), agent and judge included:
  median 6.2 s, p90 17.5 s, p99 31.8 s, max 38.7 s. So 120 s is about three times the slowest.
- **The client's 2 retries stay, now set explicitly** (`llm/client.MAX_RETRIES`). A hung request
  is most likely a lost answer, and a new attempt usually gets one. Worst case per call: 3 × 120 s
  plus about 1.5 s of backoff, about 6 minutes.
- **Connecting gets 10 s**, so an endpoint that can't be reached fails fast, not after the answer
  limit.
- **There is no "unlimited".** A value that isn't a positive number is an error: unlimited is
  what hung the run.

**Why the limit is per attempt, and why it works as one for the whole answer.** The timeout is
httpx's read limit: the longest wait for the next bytes. Our calls don't stream, so nothing
arrives until the whole answer is ready. A streaming call would need a total limit instead.

**Nothing else had to change.** Every caller already catches any exception and degrades:
- the translator: the calculation stays `BLANK()`, with the error;
- the router: the rules' own decision;
- the judge: "Not judged", and the page is unmeasured;
- the agent: "Agent run ended early", and the round's changes are assessed.

A timeout is one more such exception. langchain-openai re-raises the client's `APITimeoutError` as
its own subclass, `OpenAITimeoutError`, which is the name in the report. The live log now prints
`model call failed: …` (`on_llm_error`). The OpenAI client's retries happen inside it, so no event
shows them: the line comes after the last one.

**Verified** (`tests/test_llm_client.py`): a local server that accepts connections and never
answers, as the endpoint, with a 0.3 s limit. The call raised a timeout after 2.3 s, the server
saw 3 connections (the first attempt and 2 retries), and the live log printed the failure.

**A full Book1 refinement with the limit** (real Desktop and Azure) ran end to end, the first of
the capture work's version to do so:
- Both pages were judged (8/10, 5/10) in 61.5 s.
- Round 1 made 27 model calls in 744 s (873 k tokens, 95% read from the cache). None timed out.
- Desktop was reopened, and the dashboard was judged again at 5/10.
- Score 32 → 32, 0 resolved, so the run ended on round 0 and exited 0.
- **Not explained:** that reassessment took 143 s for one page, against 61.5 s for two. The
  report lists no slow visual and no second Desktop.

---

## 2026-12-08 — What a page capture waits for: maps, slow visuals, and a Desktop per page

**The question.** Book1's dashboard was judged in 3 of its 10 assessments (the next entry): "the
page never stopped changing". The owner, watching Desktop, saw why: between two captures, the
tab went back to the first page, then to the dashboard again, which loaded again. The owner also
asked about visuals whose measures take minutes to load, and whether another way of capturing,
such as an export to PDF, waits for every visual to load.

**What the Bridge snapshot does.** Probes with a real Desktop on copies of Book1, with added
cards whose measures were made slow on purpose (a `RAND()` sum the engine can't fold or cache):

| Probe | Result |
|---|---|
| Captures of a page Desktop isn't showing | Each one switches to the page, renders it, captures it and switches back. The dashboard's map reloaded and panned again: 3–19 % of pixels changed between captures, 5–14 s each |
| The same project opened on the dashboard (`activePageName`) | 0.37 %, then 0.00 % between captures, about 2 s each |
| A report-only reload with a new `activePageName` | The page Desktop shows doesn't change: only opening the project applies it. The Bridge has three methods (state, reload, snapshot; snapshot takes `pageId` and `scale`) |
| Cards of 2 s and 8 s | Drawn. A capture took 4.5 s plus the query time |
| Cards of 90 s and 270 s | Captured at about 35 s, blank but for a loading spinner: the snapshot waits about 30 s at most |
| Two captures of the loading card | 0.003 % apart: **the old settle rule (two captures within 0.5 %) took it as settled**, and the judge would have scored a missing visual |
| A capture after the query ended | The value (81bn): Desktop keeps computing, and caches the result |
| `$SYSTEM.DISCOVER_SESSIONS` / `DISCOVER_COMMANDS` through the Authoring MCP's DAX tool | The visual's `EVALUATE` was on a session with status 1 from about 4 s to 112 s, then 0. Desktop's `<Subscribe>` trace sessions are always active |

**Other ways to capture, ruled out.**
- Desktop's Export to PDF is reported not to wait for visuals either
  ([1](https://community.fabric.microsoft.com/idea/issues/exporting-to-pdf-does-not-wait-till-visuals-are-loaded/533563),
  [2](https://community.fabric.microsoft.com/t5/Developer/Power-BI-Desktop-quot-Export-to-PDF-quot-ist-not-wating-for/m-p/4661849)),
  and it has no interface to automate.
- The Service's ExportToFile API renders in the cloud, has a fixed render timeout ("This visual
  was not exported due to a timeout"), and needs the client's data published to a capacity.

So nothing waits for us. We wait, and the engine says when its work is done.

**How Desktop loads visuals: a timeline.** A copy of Book1 opening on its tooltip page, with
slow cards on pages of their own: Pair (two cards of about 30 s), Sixty (60 s) and Forty (40 s).
A background thread polled the DMVs every 2 s while each page was drawn once, then the engine was
left to finish, then each page was captured again:

| Time (s) | What happened |
|---|---|
| 4–38 | Pair drawn: Slow A and Slow B start together, **in parallel**, on two sessions |
| 38–73 | Sixty drawn: Slow C starts. When the next page is drawn, **Slow C vanishes after 33 of its 60 s: cancelled** |
| 72–106 | Forty drawn: Slow D starts. The capture returns to the opening page at 106, and **D keeps running** to 168 |
| 171 | **Slow C starts again by itself**, with no capture running, and ends at 314 |
| 320–370 | Final captures: Pair is spinners again (its queries run again); **Sixty (46.52bn) and Forty are drawn from the cache** in about 8 s |

So:
- **each visual sends its own query when its page is drawn;**
- **going back to the opening page doesn't cancel it, but drawing another page does;**
- **Desktop sends a cancelled query again later;**
- **a result that arrives after the capture is cached** for that page's next capture.

Queries also ran slower than calibrated after cancellations (D 94 s, the re-sent C 143 s), as if
a cancelled query kept using the CPU for a while: not proven.

**Designs dropped on the way.**
- **Waiting while the engine had any report query running (the first version today):** a page
  then waits for another page's leftover or re-sent query, and can be skipped as "still
  computing" while its own visuals are done. A worst case of half an hour per assessment.
- **Warming every page up, then one wait for the whole project (the owner's first idea):**
  each warm-up draw cancelled the page before it. A probe ended with all three slow cards as
  spinners.

**The owner's decisions.**
- **A page that won't hold still gets a Desktop of its own (option 2a).** The alternative was
  to leave the map's area out of the comparison and tell the judge the map may still be loading:
  cheaper, but the judge would see a half-loaded map. 2a costs about a minute and a data load per
  such page, each time it is judged again.
- **A time limit per page, 3 minutes;** when it runs out, the page is captured anyway and the
  judge is told which visuals were still loading. A visual that takes minutes is an edge case no
  dashboard should have, and it may be one visual among many.
- **Slow visuals are timed:** in the report, and in the agent's context.

**What changed:**
- **`desktop/engine.py` (new): an `EngineWatch`.**
  - It polls the engine's running report queries every 2 s in a background thread, with one
    Authoring MCP session, for a whole capture pass.
  - Its `QueryLog` keeps each query's start, from the engine's elapsed time, and its end.
  - `belongs` tells whether a query names the fields of a page's visuals, and `visual_of` which
    visual.
- **`session.PageCapturer`:** the one way a page is captured, used by the judge and by
  `screenshot_pages` (fidelity, corpus). Per page:
  1. It draws the page once.
  2. It waits while a query of the page's own visuals runs, up to `max_page_wait` (180 s from
     the first draw). Another page's leftover or re-sent query doesn't hold it up; a measure
     shared with another page can.
  3. It captures until two captures agree (`capture_settled`, by pixels again).
  4. A page still moving is captured again in a second Desktop opened on a copy of the project
     whose `activePageName` is that page, with a watch of its own. Only the `.pbip`, `.Report`
     and `.SemanticModel` are copied, and sources keep their absolute paths; that Desktop is
     closed in a `finally`.
- **`Capture.load_times`:** the page's visuals whose queries took 5 s or more, or were still
  running, matched to a visual by the fields they name. They go to:
  - the report: INFO "Slow to load in Power BI Desktop: …", WARNING when one was still loading;
  - `MigrationState.load_times`;
  - the agent's per-page evidence, as context and not as problems.
  - `judge_sheet(loading=…)` tells the judge that a blank visual or spinner there isn't a
    mismatch.
- **Not a graph route.** Like the settle loop, this is how one measurement is taken inside
  `assess`. Nothing in the state is routed on, so the topology doesn't change.
- **An unjudged page isn't measured.** Before, `_judge_pages` copied a page's earlier judge
  findings into the new assessment when it couldn't judge it, so they read as found again. A fix
  the agent made then counted as a failed attempt, and twice set the problem aside. Now
  `assess` returns the page's key prefix in `unmeasured`, and `reconcile` carries those problems
  over as they were, as it already did for sources Desktop couldn't measure.
- **The report opens on its first page people see.** `activePageName` was always the first
  page: Book1 opened on its hidden tooltip page. `scripts/snapshot_outputs.py` masks page ids, so
  it reports this change as IDENTICAL; it was checked on Book1's output directly.

**Verified with a real Desktop.** First version (the fallback, unchanged since):

| Case | Result | Time |
|---|---|---|
| The dashboard with its map, project opening on the tooltip page | Unsettled in the run's Desktop, then settled in a Desktop opened on it (0.02 %), tiles and bubbles drawn | 142 s |

The final version: `PageCapturer` with the 3-minute limit, on a copy of Book1 opening on its
tooltip page, with Pair (two cards of about 30 s), Sixty, Long (about 270 s), Forty (right after
Long), and the dashboard:

| Page | Took | Result |
|---|---|---|
| Pair | 78 s | Both values drawn; each card timed at 63 s |
| Sixty | 156 s | Value drawn (16 KB against 13 KB for a spinner); timed at 142 s |
| Long | 186 s | Captured at the limit, spinner; `loading` names the card |
| Forty | 156 s | Value drawn; timed at 79 s. Long's leftover didn't count as Forty's, but Forty's own query seems to have started about a minute late (the cancelled one still running?) |
| Executive Overview | 47 s | Settled in the run's Desktop: bubbles drawn, **but no map tiles**. The two captures agreed on a grey background |

- **Every query took about twice as long** as in the earlier probes (Sixty 142 s against about
  60 s). No other Desktop or engine was running. The design doesn't depend on the speed, but the
  load times reported are this machine's, at that moment.
- **The judge's note works, and showed one more case.** One real judge call on Long's spinner
  picture, with Forty's drawn card as the "Tableau" image:
  - without the note: 2/10, "the migrated visual is blank";
  - with it: 10/10 and no mismatches, a perfect score for a page with nothing on it to judge.
  - So **a page whose every visual was still loading isn't judged** (unmeasured, like an
    unsettled one). `Capture.data_visuals` counts the visuals that query data.
- **Map tiles that never arrive.** The tiles come from the Azure Maps service over the network.
  When they don't load, the picture settles on a grey map, and the judge may call the basemap
  missing. This was seen once before (2026-11-30). Left open (BACKLOG).


**A full Book1 run with the first version** (`--refine --reference-images
samples/Book1/screenshots`, real Desktop and Azure OpenAI):
- **The dashboard was judged in both assessments** (5/10, then 4/10), against 3 of 10 before.
  Each assessment took about 55 s.
- **The second Desktop wasn't needed.** Book1 now opens on the dashboard, so the dashboard is the
  page Desktop shows and its captures held still. The tooltip page, now captured away from the
  shown page, settled too. The fallback is proven by the scripted case above, not by this run: a
  workbook with a map on a page other than the first will use it.
- **Round 1 made the dashboard worse** (score 33 → 35, "Enabled the map's filled-area…"), so the
  run ended on round 0. This is the regression risk the owner left to the corpus runs (BACKLOG
  4.7).

**Two full Book1 runs with the final version** (same command):
- **The first measured nothing, and said so only as INFO.** Both captures failed with
  `BRIDGE_ERROR: Host is not ready to accept operations`, about 150 s each (the CLI's own retry
  budget). The assessment took 306.8 s. The run then found 0 problems, ran 0 rounds, reported
  "score 0 -> 0" and exited 0: on Book1 every problem comes from the judge.
  - Not reproduced: a script on a copy of that run's project (open it, load its data, capture
    both pages with no engine watch, with one, and through `PageCapturer`) succeeded at every
    step, and so did the rerun's captures.
  - Desktop's trace logs hold nothing for that time: tracing is off by default.
  - It is the message a stuck Desktop gave on 2026-12-01 ("loading project"). Cause unknown;
    BACKLOG has what to record if it recurs, and the reporting gap.
- **The second judged both pages,** 8/10 and 5/10, with no slow visuals, in 58.9 s against about
  55 s before. So the engine watch adds a few seconds on a page that loads quickly. 3 problems
  (S2) went to round 1.
- **Then it hung on a model call for over 3 hours.** The agent's 8th call never returned. The
  run's only open connection was to the Azure OpenAI endpoint, with no Bridge or MCP process
  running. `AzureChatOpenAI` defaults to `timeout=None`, which the OpenAI client takes as no
  timeout, and `build_chat_model` sets none. Stopped by hand; fixed the same day (the entry
  above), where a later run did complete a round.

## 2026-12-07 — Refinement's cost: what a round spends, and the calls it wasted

**The question.** Round 1 of the first real run cost 1.2 M tokens, 34 model calls and 620 s
(the next entry). Was that the conversation's size, wasted calls, or both? The owner chose to
measure first. Trimming the conversation, or a token budget per round, will be decided from the
numbers.

**What the two real runs' logs showed:**
- **No cost by kind.**
  - The live log added up only `total_tokens`. LangChain reports each answer's cached input and
    reasoning tokens (`usage_metadata`), and we dropped them.
  - Azure caches a prompt's repeated start (1,024 identical tokens or more) and bills cache reads
    at a discount. So a total can't say what a round cost.
- **Wasted calls.**
  - Run 1: 13 of its 34 calls were saves refused as invalid JSON.
  - Run 2, round 2: 4 of 4 saves were refused. The agent gave up and 4 problems were set aside.
  - The refusal named a line and column, not the text there, and the agent twice sent the same
    text again.
- **A broken lookup.** `lookup_formatting` with a search containing `|` answered "the CLI isn't
  installed". npm's `.cmd` shim runs through `cmd /c`, which reads `|` as a pipe.
- **A latent trap.** A message whose tool calls don't parse has no valid `tool_calls`, and the
  agent loop takes such a message for its final answer. The round would end with no report.

**The owner's decisions.**
- The agent keeps saving whole files, but sends each one as a JSON object, not as a string.
- Measure first.

**What changed:**
- **Tokens by kind** (`observe/usage.py`).
  - The live log's `done` line for every LLM step gives `in N (cached N), out N (reasoning N)`, and
    so does each round's line in the report, with the round's model calls.
  - `run_agent` counts through a callback that LangChain adds to every run inside it
    (`counting_usage`). A run cut off by its budget is counted too. A callback passed in the run's
    config would have replaced the live log and the traces instead of joining them.
- **Saves are JSON objects:** `write_page` and `write_visual` take `content: dict`.
- **An unparsable call is answered** (`after_model` middleware): with where its JSON breaks (the
  line, the text around it, a marker under the spot), then the model is asked again. Valid calls in
  the same message still run.
- **Tools refuse arguments they don't declare.**
  - Found in the first run after the change: the model sent a visual's `"annotations"` beside its
    file, not in it.
  - LangChain drops an undeclared argument silently, so the save lost the visual's `t2pbi.sheet`
    annotation, its tie to the Tableau sheet, which the checks and the judge find it by.
  - The extra argument is now refused. A save that drops that annotation is refused too, as a
    rename is.
- **Pinned npm CLIs run as `node <script>`** (the package's `"bin"`), not through the `.cmd` shim,
  so arguments reach them as given. The PBIR validator gave the same answer both ways on one
  project.

**The cause of the refused saves wasn't what I expected.**
- I had assumed escaping: a file written as a string inside the call's JSON.
- The one refused save that could be read (from the trace of run "B before") was a miscounted
  brace instead. A title literal needs five closing braces before `]`, and the agent wrote four, in
  a file written on one line of 2,378 characters.
- Sending objects removes the escaping, but not the counting. The reply saying where the JSON
  breaks is what addresses that.

**Verified.**
- *Spikes with the real deployment:*
  - A tool argument typed as an object arrives as a `dict`.
  - A history holding a call with unparsable arguments, answered with an error message, is
    accepted, and the model sends the call again, valid.
  - The strict tool schemas (`additionalProperties: false`) are accepted.
- *The first pass's snapshot is identical.*
- *Four runs with the real model and Desktop, traced in Phoenix:* two before the fixes (with the
  measurement), two after. A is Book1 as is (`--refine --reference-images`); B is Book1 with the
  first-pass translator silenced (run 2's wrapper).

| run | round | model calls | tokens | input from cache | output (reasoning) | refused saves | failed lookups |
|---|---|---|---|---|---|---|---|
| A, before | 1 | 9 | 82 k | 86% | 3.3 k (2.0 k) | 0 | 1 |
| A, after | 1 | 11 | 128 k | 88% | 3.5 k (2.1 k) | 0 | 0 |
| B, before | 1 | 13 | 208 k | 92% | 3.9 k (1.5 k) | 1 (JSON) | 2 |
| B, before | 2 | 14 | 370 k | 91% | 12.3 k (7.7 k) | 0 | 3 |
| B, after | 1 | 17 | 320 k | 92% | 5.6 k (3.4 k) | 1 (annotation) | 0 |
| B, after | 2 | 16 | 414 k | 92% | 11.3 k (7.3 k) | 0 | 0 |

**What the numbers say:**
- **The cache.** About 90% of every round's input is read from Azure's cache. Resending the
  conversation is mostly billed at the cached rate. Output, reasoning included, is 1–3% of the
  tokens.
- **Variation.** Rounds vary more from run to run than between before and after. The agent's own
  choices decide a round's size: how many visuals it rewrites, how many lookups it makes. Fewer
  wasted calls didn't make rounds smaller here: the lookups that now answer were used, and more
  saves were made (9 against 5 in B).
- **The failures.** None of the failures happened in the runs after the fixes: no unparsable save
  and no failed lookup. One save that dropped a sheet annotation was refused and redone on the next
  call.
- **The 1.2 M round.** Run 1's round (34 calls, 13 refused saves) didn't recur in four runs. It
  was the tail, not the typical round.

**Left for the owner** (BACKLOG 4.7): trimming the conversation, or a token budget per round.
Removing old tool results changes the prompt from that point, so the reads after it are billed at
the full input price. With 90% of the input cached, a trim would have to remove a lot to pay off.

**Found on the way.**
- **The dashboard is rarely judged.** Book1's dashboard (with its Azure map) was judged in only
  3 of its 10 assessments in these runs. The others said "the page never stopped changing" (2–10%
  of its pixels still moving after 5 captures). Its judge problems are then carried over, not
  measured again. In BACKLOG 4.7.
- **The live log printed a missing optional argument as `'None'`.** The tools got `None`; the log
  now prints it so.

---

## 2026-12-07 — Refinement in rounds

**The owner's decision.** Refinement used to work one item at a time: pick a page, let the agent
change it, then measure again, decide, and commit or revert, page after page. The owner's point:
the measuring is the expensive part, and so is reopening Desktop after any model change (about a
minute on Book1), retaking screenshots and asking the judge. Doing it after every fix doesn't
scale, and issues often share a cause. The new loop:
1. Assess everything into one issue list, by level and severity.
2. Let the agent fix the most severe five at once, planning which belong together.
3. Reopen Desktop and assess everything again.
4. Go through the whole list: resolved, still open, new.
5. Rank it again and run the next round.

**Further decisions:**
- **Ranking.** Code ranks the list. The agent groups and plans within the round's five, and may
  fix a lower problem with the same cause.
- **Every round is kept.** Nothing is reverted inside the loop; a regression is a new problem on
  the list.
- **Git.** One commit per round. The commit per change, gated on metrics, was questioned and
  dropped.
- **Model problems** are one per object (a measure or a calculated column).
- **"Fixed" for an untranslated calculation:** real DAX (not `BLANK()`, not a bare literal),
  accepted by the engine.

**What this reverses.** These, from earlier today, are gone:
- the per-change gate (`judge_verdict`: "nothing that passed may fail", one retry per page);
- phase 2's "a change Desktop refuses is reverted";
- phase 3's project work item.

A refused project is now simply the S0 problem of round 1. What phase 1 built stays: every run
proving the project opens, the refusal evidence, `ProjectRefused` and the agent's
`open_in_desktop`.

**The issue list (`refine/problems.py`).**
- **Identity.** A problem is keyed as its check is keyed (`"<page>::<check>"`,
  `"(model)::<check>"`, `"(project)::opens in Desktop"`). The judge's findings are keyed by page
  and rubric criterion. So the same problem is recognized round after round without matching
  text.
- **Severity** is the first-pass loop's scale, decided by code from the check:
  - S0: doesn't open or validate;
  - S1: missing or empty (broken or untranslated measures, visuals without data, missing fields);
  - S2: wrong meaning (visual type, unexpected fields, the judge's chart type, fields, date level
    and colour);
  - S3: wrong behaviour or slice (sort, tooltip pages, the judge's layout);
  - S4: looks different (titles).
- **Ranking.** Ties go to the problem that reaches more pages: a measure shown on two pages
  before a title on one.
- **First-pass report lines** can't be measured again, so they are context in the agent's brief,
  not problems.
- **Untranslated calculations.** The first pass records what it gave up on
  (`state.untranslated`). The check reads the object's DAX from the files: still `BLANK()`, a
  bare literal, or deleted means not fixed.

**Reconciling.** Only the sources an assessment could measure decide anything. While Desktop
refuses the project, its engine, the data facts and the judge can't run: their problems are
carried over, never counted as resolved.
- **Judge noise.** The judge looks again only at pages the round changed, or at every page after
  a model change. Elsewhere its findings are kept, so its noise doesn't move problems nobody
  touched.
- **Setting aside.** A problem targeted twice without success, or skipped by the agent with a
  reason, is set aside, so the next round reaches other problems.
- **Stopping.** The loop stops when nothing is left to work on, after `max_rounds`, or after a
  round without a better score. Scores are compared only when Desktop opened the project both
  times: as it starts opening, more becomes measurable, and more problems appear. *(Reversed
  2026-12-08: a fixed budget of rounds; a round without a better score no longer stops the run.)*

**A safety net of my own, accepted with the plan.** "Every round is kept" means a late round can
be worse than an earlier one, or one Desktop refuses. `finalize_refine` therefore ends on the best
assessed round: the lowest score among the rounds Desktop opened. *(Reversed 2026-12-09: rounds
aren't scored; the project ends on the latest round that opens and validates.)* It returns the files to that
round with a commit of its own (`Workspace.restore`), and the worse round's commit stays in the
history. If Desktop can't be used after a round (`[lost]`), that round can't be assessed, so the
run ends on the best one before it.

**Why the agent can now fix untranslated calculations better than the translator did.** It gets
what the translator had:
- the schema, from `expression_translator.schema_context`;
- how each sheet computes a table calculation, from `view_contexts`;
- the translator's rules, now public as `translation_rules`.

It also gets tools (read the model, write and test) and Desktop's engine checking each save. The
translator only had the offline bracket and reference checks.

**Verified with the real model (Azure), the real Desktop and the owner's Book1 screenshots.**

*Run 1: Book1 as the first pass leaves it (`t2pbi migrate --refine --reference-images`).*
- **The start.** The first pass translated everything. The assessment found 4 problems, all S2
  and all from the judge: the dashboard's chart type, colour split and fields (filled map and
  area charts), and the tooltip page's colour. Score 32.
- **Round 1:** 620 s, 34 model calls, 51 tool calls, **1.2 M tokens**. The agent reported FIXED
  on all four. It set `areaShow` on the line charts, which leaves them line charts. It also
  switched the Azure map to a filled-map layer, after which the judge said the map plots no data.
- **The reassessment:** 0 resolved, 0 new, score 32 -> 32. That stopped the loop: no
  improvement.
- **What it shows.** Measuring, not the agent's word, decides what is fixed. Book1's remaining
  gaps (filled map, area marks) are first-pass mapping work, not refinement.
- **Three weaknesses:**
  - The map's regression kept the judge's key (`judge:fields`, new wording), so it wasn't
    counted as new.
  - Rounds 0 and 1 tied at 32, and the tie rule ("the later round") ended the run on the worse
    files.
  - Every model call resent the whole conversation with its 6 images and full visual.json
    files.

*Run 2: the same, with the first-pass translator silenced* (a scratch wrapper answers nothing to
its prompts; the router, the judge and the agent are real).
- **The start.** 4 calculations left `BLANK()`. 15 problems (S1: 9, S2: 6), score 273.
- **Round 1:** 82 s, 9 model calls, 124 k tokens. The agent translated all four.
- **The reassessment:** **11 resolved, 0 new, score 273 -> 32**. That covers the four model
  problems, the visuals that had no data because of them, and the tooltip page's picture (judge
  2 -> 8/10). One cause, fixed once, cleared its effects on every page: what rounds are for.
- **Round 2:** the 4 judge problems. The agent's `check_issues` said "none failing in the
  files", and the agent took that as fixed and skipped all four, so they were set aside. Fixed
  the same day: `check_issues` now says, per target, which it can't check from the files (judge,
  data, engine) and that only the assessment after the round measures them.
- **The whole run:** 452 s.

The three weaknesses are in BACKLOG under 4.7, waiting for the owner's decision.

---

## 2026-12-07 — Every run proves the project opens in Power BI Desktop

**Why.** The architecture review found that "the project opens in Desktop" was a check nowhere.
- The first pass never opened Desktop, so a project Desktop refuses could leave with exit code 0.
  The validators don't catch it: a circular dependency through context transition passes both
  (see the 2026-12-03 entry).
- In refinement, a refused project, a missing Desktop and a sign-in dialog all became
  `desktop_pid = None`, and the run went on with checks only.

**The owner's decisions:**
- Every run must prove the project opens.
- Desktop evidence is required for refinement.
- The first pass opens the project, loads the data and checks the measures.
- A refused project is recorded with as much of Desktop's own feedback as possible, and is then
  handled by the refinement agent. Nothing is blanked automatically: the owner judged that fixing
  a refusal needs reasoning.

**What Desktop says when it refuses a project: experiments, not assumptions.** A Book1 copy was
given two calculated columns in `Orders`, each with `CALCULATE(SUM(...))`. That is two context
transitions in one table, so a cycle. The real Desktop (2.160, Store) showed "Issues were found".
- **UI Automation** sees the dialog as empty panes: its content is web content, and nothing reads
  its text.
- **Desktop's trace log** for that process was empty: tracing is off unless the user turns it on
  in Desktop's options, and that isn't ours to change.
- **"Copy details to clipboard"** would overwrite the user's clipboard, so it isn't used.
- **An image of the dialog's window** (PrintWindow on its handle: that window only, never the
  screen) holds everything: "There's a problem with the definition content in your Power BI
  Project. A circular dependency was detected: Orders[Cycle B], Orders[Cycle A], Orders[Cycle B]."
  Desktop names the culprits.
- **Windows' own OCR** (`Windows.Media.Ocr`, from Windows PowerShell 5.1's WinRT projection; local,
  about 2 s) read the raw image with two errors: "Power 81", and "Cyde B" for "Cycle B". It read
  the cycle exactly from a copy three times larger with the dark theme inverted (only "Power Bl"
  remained, fixed by a one-word rule). As a safety net, each `Table[Name]` in the text is matched
  to the model's real names. A misread letter maps to the one object it can be; a name as close
  to two objects as to one is left as read.

**What was built (phase 1 of 3):**
- `open_desktop` moved into the first pass, after `validate_pbir`, followed by `close_desktop` when
  no refinement follows.
- `bridge.ProjectRefused` is raised for a refusal dialog, with the dialog's image captured before
  the dead Desktop is closed. Any other failure stays a plain `BridgeError`: this machine's
  trouble, not the project's.
- `desktop/refusal.py` turns the image into a `DesktopRefusal`: title, message, named objects,
  image.
- State: `desktop_status` (open, refused or unavailable), `desktop_refusal` and `desktop_report`.
- What the run reports:
  - refused: an ERROR with Desktop's message, the objects and the image path;
  - unavailable: an ERROR, "not verified";
  - a broken measure: an ERROR;
  - data that doesn't load: a WARNING, since a source this machine can't reach does that too.
- The CLI won't start without Desktop's tools (Bridge, Authoring MCP, the accepted EULA), and
  `--no-desktop` is gone. `use_desktop` stays for tests and offline scoring only. `ingest`
  refuses refinement without it.
- Tests: an autouse guard fails any test that reaches the real Bridge. It was added after the
  first test run under the new graph launched a real Desktop from a test that validated without
  turning Desktop off. Desktop is faked with `fake_desktop`.

**Phase 2: the refinement gate protects opening.** Before this, `sync_desktop` set the pid to
None when Desktop wouldn't reopen, and `review_item` then reviewed "without Desktop" and could keep
the change: a change that broke opening could be committed. Now:
- **The check.** Desktop refusing the files puts `(project)::opens in Desktop` in `model_facts`,
  which the review always uses. The ratchet ("nothing that passed may fail") refuses the change,
  with no new gate logic. Any other failure to open while a change awaits review counts against
  the change too, with the error as the reason: the last kept files opened.
- **A failed reload.** It no longer leads to a verdict without a picture. The review returns
  without one, `sync_desktop` reopens Desktop on the files, and the review runs again there.
  `desktop_report` (a fingerprint of the report Desktop was given) tells the review whether a
  reload is needed.
- **Desktop lost.** If Desktop no longer opens the last kept files, it is unavailable: refinement
  stops there, and the project stays at its last kept commit.
- **Staleness.** Desktop must be reopened when it was given another model, or when it refused a
  report other than the one on disk. A report change on an open Desktop needs only the reload.

Tests: a model change Desktop refuses (two context-transition columns, faked) is reverted with
"now failing: (project)::opens in Desktop", and Desktop is reopened on the last kept files. A
report-only change whose reload fails and which Desktop then refuses is reverted the same way.
Desktop lost for good stops refinement with the change not kept. The test guard now also fails a
test that reaches the real Authoring MCP server.

**Phase 3: a refused project is the agent's first work item.** With `--refine`, a project Desktop
refuses is refined (before, refinement was skipped).
- **The item.** `assess` makes the project the only item, a `WorkItem` of `kind="project"` with
  page `(project)` and the problem `opens in Desktop`. There is no Desktop evidence about the
  pages until the project opens.
- **The brief.** What Desktop said, the TMDL of the objects it names, the model's measures and
  calculated columns, and the dialog's image. The system prompt lists what makes Desktop refuse a
  project the validators pass:
  - context transition in two calculated columns of one table;
  - a sort-by column computed from the column it sorts;
  - duplicate measure names, or a measure named like a column.
- **`open_in_desktop`.** A tool that opens the project as it is now and closes it again (about
  40 s), at most `max_desktop_probes` times (default 4) per run. Without it, the agent would get
  one verdict per turn.
- **The review.** The target is `(project)::opens in Desktop`, through the ordinary targets of
  `judge_verdict`. Whatever Desktop's engine finds once the project opens doesn't count against the
  change: nothing could be measured before.
- **After it opens.** A kept project change routes to `assess` again (`reassess`), so the pages
  are measured with Desktop's evidence and refinement goes on. `failing_at_start` keeps its first
  value.
- **If the agent can't fix it.** `finalize_refine` warns that the pages weren't refined, and
  `(project)::opens in Desktop` stays among the errors, so the exit code is 1.

The route is named `reassess`, not `assess`: LangGraph leaves a conditional edge's label empty
when the route has its target's name, so the diagram couldn't draw it as a decision.

---

## 2026-12-07 — `validate_model` removed; both validators required

**Decision (the user's).** The `validate_model` node is gone, and the two output validators (TMDL
with TOM, PBIR with `powerbi-report-author`) are required, as the LLM is: `t2pbi migrate` exits 2
when either isn't installed, and `--no-validate` is removed.

**Why `validate_model` could go.** It checked the in-memory model before writing: duplicate table
names, tables without a partition, relationships to missing columns. It came first, when nothing
checked the written files; step 2 (2026-11-25) added `validate_tmdl`, which checks the files as
written. Verified by breaking a written Book1 model three ways and running `tmdl-validate`:
- a duplicate table: caught ("objects cannot be merged because both declare the same property");
- a relationship to a missing column: caught ("refers to an object which cannot be found");
- a table with no partition: **not** caught; TOM accepts it. The mapper builds a partition for
  every table, so only a mapper bug could produce one; the check moved into the real-workbook
  tests (`test_model_is_structurally_valid`) as plain assertions, not into the graph.

**Why both validators became required.** With `validate_model` gone, the TMDL validator is the
model's only structural check, and the one thing between a writer bug and a project Desktop
won't open. A validator that's optional is one an end user can run without, the same argument as
for the LLM (2026-12-01).

**What stays.** `MigrationContext.run_output_validation` and the graph's `skip` route remain, for
tests and offline scoring only (most tests turn validation off to stay fast, and tests that need
a tool are marked `external`). A library caller that runs `migrate()` without a tool gets the
project with a WARNING per check that didn't happen ("wasn't validated"); before, an INFO.

---

## 2026-12-03 — The first-pass loop: 14 public workbooks, rendered and compared, 57 commits

**What it was.** An unsupervised improvement loop on branch `firstpass/loop` (2026-11-30 to
2026-12-03), standing instructions in [docs/loop-brief.md](loop-brief.md). For each workbook of the
local corpus (14 Tableau Public workbooks in `samples/local/`, each with the owner's Tableau
screenshots), the loop:
1. migrated it with its packaged extract as data (`use_packaged_data=True`, first pass only:
   `refine=False`);
2. rendered it in Power BI Desktop (`scripts/fidelity.py --local --render`);
3. compared each page with the Tableau screenshots, the emitted JSON and the data facts;
4. fixed the most severe, most widespread gap in `parse/`, `mapping/`, `emit/` or `ir/`.

Severity order: S0 doesn't open or validate, S1 missing or empty, S2 wrong meaning, S3 wrong
slice (filters, sort, stacking), S4 looks different. The owner delegated the mapping decisions on
2026-12-01: "retain the source analytic intent and the migrated visuals look similar", each
decision grounded in Microsoft's documentation and logged.

**The ratchet, for every commit:**
- pytest and ruff on the staged tree alone (exported index);
- the Book1 oracle doesn't drop;
- the deterministic corpus score (`fidelity.py --local`, no LLM) loses no check in any workbook,
  and no validator error appears;
- every project that opened still opens in Desktop;
- no visual gains a "no data" fact;
- the changed workbooks' pictures don't look worse than before.

A change that loses scorer checks by construction (the scorer expects the old binding) was kept
only when the pictures showed Tableau's result, and logged for the owner (BACKLOG, "Scorer").

**Results.**
- Deterministic corpus: 2153/2981 (72%) at the first 14-workbook baseline, 2895/3249 (89%) at the
  end. The parser now reads more, so there are more expectations.
- Validator errors: 2 to 0. Book1 oracle: 57/64 to 71/72.
- Last full LLM render (ev32): all 14 projects open and refresh, 2957/3249 (91%).
- call_center and account_management had never opened in Desktop before; both do now.

**Lessons on running it.**
- Render only the workbooks whose output changed, plus those a prompt change touches. Score all
  14 deterministically on every change, and render everything at milestones (owner, 2026-12-01).
- A Power BI Desktop the run didn't record launching isn't necessarily the owner's. One that
  showed "Issues were found" for a day had been launched by an early probe of the loop and never
  closed. Check a process's start time against the run's own launches before touching it.
- Commit `290dd67` carries the previous commit's message by mistake; the right message is attached
  as a git note (`git log --notes`). History wasn't rewritten.

**Left open:** manual sorts (branch `firstpass/manual-sort`, see the next entry), member aliases
(`stash@{0}`, waiting for a scorer decision), and the items in BACKLOG under "First-pass gaps
from the corpus loop".

## 2026-12-03 — Circular dependencies: what Desktop counts that our check doesn't

**The symptom.** Desktop refuses the whole model with "Issues were found … A circular dependency
was detected", and no report opens. TOM's deserializer (`tmdl-validate`) and the PBIR validator
both accept the same files, so nothing before Desktop sees it.

**Four shapes found in the corpus.** The first three are now rejected by `check_dax`, and the
fourth is parked:
1. **A measure that references itself.** web_traffic: the LLM wrote the measure's own name as a
   column inside SUMX. `dependency_cycle` follows references breadth-first, and the repair
   feedback names the cycle.
2. **A calculated column that groups its own whole table.** medical:
   `SUMMARIZE(ADDCOLUMNS(FILTER(ALL('T'), …)))` inside a column of `'T'`. It depends on every
   calculated column of `'T'`. Rejected by `groups_own_table`.
3. **A calculated column whose CALCULATE removes only some of the row's filters.** spend:
   `{FIXED : MIN([Date])}` written as `CALCULATE(MIN('T'[Date]), ALL('T'[Date]))`. Context
   transition filters every column of the current row, so the result is per row *and* depends on
   every other calculated column. Rejected by `keeps_row_filters`; the recipe is `ALL('T')` or
   `ALLEXCEPT('T', <FIXED dims>)`.
4. **A sort-by column computed from the column it sorts.** This is the manual-sort order column,
   `SWITCH('T'[Stage], "Mutual Interest", 1, …)`. account_management was refused in Desktop (ev34)
   although the guard had judged each sorted column row-local: its chain was Closed Won → Stage
   Name - Adj. → Stage Name, plus loaded group columns. Not diagnosed yet; the work is parked on
   branch `firstpass/manual-sort`, unmerged.

**The rule behind 2–4.** A calculated column whose DAX transitions context (CALCULATE, a measure
reference) or scans its own table depends on *every* column of that table, the calculated ones
included. Two such columns in one table are a cycle. That is why sets map to columns without
CALCULATE (2026-12-01 entry).

**Owner's flag, for future work.** Our cycle check follows explicit references only, so the code
can still generate cycles Desktop refuses. The fix is a model-level check that knows both:
- context transition, as an edge to every column of the table;
- `sortByColumn`, as an edge between the sorted and the sorting column.

Run it on the assembled model before writing (BACKLOG).

## 2026-12-03 — Table calculations: how a sheet computes them, quick calcs, sorted columns

A Tableau table calculation (INDEX, LOOKUP, RUNNING_*, WINDOW_*, RANK*, TOTAL) is computed across
the marks of a view, along the columns the sheet addresses ("Compute using"). The formula alone
doesn't say which, so the LLM used to answer BLANK(): that was 17 of the corpus's 27 fallbacks.

**Addressing.**
- Tableau writes the direction of travel, not the shelf: `ordering-type="Columns"` is Table
  (down), along the *Rows* dimensions; `"Rows"` is Table (across), along the Columns dimensions.
  call_center's calls by channel (Channel on Rows, ordering Columns) reads
  32.30/25.06/22.68/19.96% down the rows in the screenshot.
- `"Pane"` is the innermost Columns field, restarting at each outer header.
- `"Field"` is one named field.
- See `quick_calcs.addressed_columns`.

**The translator's view.** `expression_translator.view_contexts` tells the prompt, for each sheet
showing a calc, the model columns it runs along and their order. The prompt gives the DAX window
recipes over `R = ALLSELECTED(those columns)`.
- Only the positional functions are wrapped in `IF(ISINSCOPE(...))`. TOTAL and WINDOW_* are not:
  a visual that doesn't group by that column would otherwise show nothing.
- Up to 10 views go into the prompt. hospitality's "Top COUNT" is shown along 4 columns; with the
  old limit of 3, the fourth sheet got no branch and no highlight.
- A rank orders by its argument, never by the view's order.

**Quick table calculations** (`pcto`, `pcdf`, `diff`, `cum` on a shelf) are written
deterministically as measures (`quick_calcs.quick_calc`) and bound in place of the plain
aggregate. `ORDERBY` takes (column, order) pairs: `ORDERBY(Year, Quarter)` reads Quarter as
Year's order and fails the query.

**Along a sorted name column** (a month or weekday name, sorted by its number), a visual groups
by both columns, so each mark's filter holds its number too.
- A window or rank over `ALLSELECTED(Weekday)` alone keeps that filter, and every other mark
  computes blank. call_center's "Top Day" ranked every weekday first, so every bar was green.
- The relation now holds the sort column, and the order follows it (`quick_calcs.window_columns`;
  the view context says the same to the LLM).
- Checked in Desktop: only Friday is true, 5,570 calls, as Tableau shows.

**A filter keeping ranks 1..N** of RANK*(x) or of INDEX() over marks sorted by a measure, along
one column, becomes that column's Top N by x (`_table_calc_top`). This is Tableau's Top N idiom on
a computed rank.

## 2026-12-02 — The LLM's DAX: what `check_dax` rejects, and what is no longer asked

Each rule below came from a visual showing "Something's wrong" in a render, traced to one
translation with an engine query. Before adding a rule, every distinct expression of the earlier
renders was scanned, so the rule fires on real cases and not on valid DAX. A rejection goes back
to the model on the `repair` route with a recipe. The rules, beyond balanced delimiters and the
cycles above:
- **A bare model column in a measure** fails at query time ("A single value for column ... cannot
  be determined").
- **`DATE(y, m, DAY(d) - n)` or `DATE(y, m, 0)`.** A day before the 1st errors the whole column;
  MS Learn gives the day as 1–31.
- **A reserved VAR name** (`VALUE`, `DATE`, `SUM`, `FILTER`, … or a table's name). MS Learn
  publishes no list, so Desktop was asked directly: 142 of 414 function and keyword names are
  refused.
- **One operand after another with no operator** (`0.0 ilaas`, a VAR chain without RETURN).
- **Tableau's row count written as a column**, `'T'[T_<32 hex>]`, which should be
  `COUNTROWS('T')`.
- **RELATED with no relationship** leading to the table.
- **A measure in a CALCULATE True/False filter**, which Power BI forbids.

What is no longer asked of the LLM, because the input already answers it:
- **Constant formulas.** `0`, `MIN(1)`, `AVG(0)` are written as the number. The model once
  answered `AVG(0)` with "0娱乐主管", which passed the delimiter check.
- **Parameters.** Each is a measure fixed at its saved value, and the prompt lists them.
- **Per-datasource names.** One internal name can be two fields in two datasources; the schema
  lists them per table.

Still only warnings: a reference to an unknown column. Tableau formulas can name source columns
that aren't workbook fields. With packaged data that's no longer true for qualified references,
so turning them into errors is a pending decision (BACKLOG).

## 2026-12-02 — A sheet on a dashboard gets no page of its own (owner decision)

account_management's workbook leaves all 44 sheets visible, all of them on its one dashboard, and
the migration made 45 pages. The owner's rule: a worksheet that appears on a dashboard is only a
visual on that dashboard's page, hidden or not. Only a sheet on no dashboard keeps a page of its
own.
- Changed in the mapper (`_gets_own_page`) and, with the owner's approval, in the scorer:
  `fidelity/derived.py` and `numeric.py` look for the sheet on its dashboard.
- Book1's `expected.toml` puts its 4 dashboard sheets on "Executive Overview".
- The refine-loop tests that assume a page per sheet use a new fixture, `book1_sheets_twb` (Book1
  without its dashboard).
- Pages: account_management 45 → 1, superstore_analysis 21 → 6.
- **Open for the refiner:** `refine/agent.py` `tableau_facts` lists `hidden_sheets_shown_here`
  only for hidden sheets; under this rule it should list every sheet on the dashboard.

## 2026-12-02 — Worksheet → visual: the rules the corpus taught

Each rule was checked against the Tableau screenshot in a Desktop render; the counts are corpus
scans.
- **Bar tables.** Measures side by side on Columns with dimensions on Rows are a column of bars
  per measure, each on its own axis. That's a table with data bars (`tableEx`, or `pivotTable`
  when a dimension is crossed with them), not one chart mixing amounts and percentages.
- **Crosstabs.** Dimensions on Columns with a measure per cell, or a highlight table, become a
  matrix.
- **Lists on constant axes.** A dimension on Rows, the same MIN(-1) repeated across Columns, and a
  field as text in each pane become a table without the constant.
- **No continuous field on Rows or Columns** means a table: Tableau draws an axis only for a
  continuous pill. A discrete measure on a shelf (a rank, Index()) is a header and goes to the
  tooltips, never to Y.
- **Tableau's recipes.**
  - Pie on a dual axis of two constants → `donutChart`.
  - Square marks sized by a % of Total across one Columns dimension → 100% stacked bar.
  - GanttBar sized by `-[X]` → waterfall.
  - Bars plus a line on a dual axis of Rows → line and clustered column chart.
  - A Line through Measure Values across categories with no date (a lollipop) → bars.
- **Dual-axis tracks.** A measure constant over the view, folded behind the real one (a progress
  bar's track), is dropped: Power BI has one axis per chart, and the track summed per member
  dwarfed the real bars.
- **KPI text blocks.** A customized label of several measures ("$3,820 / Previous 7 days:
  $20,950 (-81.8%)") becomes a `cardVisual`. Its callout and reference label are two generated
  text measures, each in its field's number format (`kpi_labels`).
- **Lines.** Automatic marks along a continuous date, or an exact continuous date, draw a line.
  Lines are straight (`lineChartType: linear`): the base theme smooths them, Tableau doesn't.
- **Dashboards.**
  - Text zones become text boxes, with runs, colours, sizes and alignment.
  - Titles Tableau hides stay hidden (279 of 371 dashboard sheets).
  - A sheet's legend shows only if the dashboard has a legend zone for it.
  - Power BI's automatic subtitle is off.
  - Zones under 2 px, sheet swaps' collapsed panes, are hidden visuals.
- **Colours.** Tableau's palette maps colour a chart's series and values per value; a highlight
  calculation the chart doesn't draw becomes a colour measure, and Measure Names colours each
  measure (`data_colors`).
- **Numbers** show in the field's Tableau number format (`number_formats`). A parameter inserted
  in a title or text shows its saved value.
- **Filters.**
  - include/exclude, Top N, ranges of members (between), and anchored relative-date ranges become
    visual-level filters.
  - A filter Tableau applies to every sheet of a datasource (`<shared-views>`) reaches each of
    them: account_management shows $50.17M, Tableau's figure, instead of $173.78M.

## 2026-12-01 — Owner delegated the mapping decisions: calcs, sets, date levels, parameters

The owner delegated the decisions the loop had stopped for: "retain the source analytic intent
and the migrated visuals look similar". Grounded in MS Learn, "Use calculation options": a
calculated column has row context and can go in slicers, filters, rows and axes; a measure only
in values and visual-level filters.
- **Row-level calcs become calculated columns.** The parser classifies each calc from its formula
  (`row_level`). Aggregate or table-calc functions outside a FIXED LOD, INCLUDE/EXCLUDE, or use of
  an aggregate calc make a measure; anything else is a column, FIXED LODs included. That's about
  420 of the corpus's 865 calcs. The column goes on the table whose columns it reads, with a
  row-context translation prompt.
- **Sets** become TRUE/FALSE calculated columns, without CALCULATE (see "Circular dependencies").
  **Groups** become `SWITCH(TRUE(), col IN {…}, "label", …)` columns.
- **Date levels** become calculated level columns per level used ("<date> Month Start", "<date>
  Weekday", …), not auto date/time tables. Month and weekday names are sorted by a hidden number
  column, and a part filter (month = 7) filters the number. MS Learn recommends this for known
  grouping in anything beyond simple models. The scorer accepts the level columns.
- **Parameters** become measures fixed at their saved value (display folder "Parameters").
  They're forward-compatible with what-if parameters, which keep the same name; the interactive
  part is still open.
- Scores: 2353 → 2694/2981 deterministic; Book1 57 → 63/64.


## 2026-12-01 — The LLM is required: no more no-LLM mode

**Decision (the user's).** t2pbi is an agentic accelerator; a user of the finished product must
not run it without an LLM. This reverses the rule, held since the graph refactor, that every
LLM path falls back to a deterministic result and the graph completes with `chat_model=None`.
- *Gone:* the `no_llm` route and the `flag_untranslated` node, the CLI's `--no-llm`, and the
  routers' `chat_model is None` checks (`route_refine` now asks only whether the run wants
  refinement). `map_visuals` always uses the LLM router.
- *Required:* `MigrationContext.chat_model` has no default; `ingest`, the graph's entry, refuses
  a context without one, and the CLI stops with a message when Azure OpenAI isn't configured.
- *Kept, also the user's call:* an unusable answer degrades and is reported, as before (a
  calculation stays `BLANK()` with an ERROR after its attempts, an unmatched sheet is skipped with
  a warning, the agent's run ends and the review decides). The refine option stays.

**Tests and offline scoring keep running without an LLM** (the user: what matters is the end
user). They pass `t2pbi.llm.NoAnswerChat`, a chat model that answers every call with nothing,
so each LLM step takes the failure path above. That keeps them offline and repeatable without a
mode in the graph: the snapshot's `nollm` run, `scripts/fidelity.py` without `--llm` (the
first-pass loop's deterministic ratchet) and CI all use it.

**Verified.** 270 tests pass; ruff clean. Snapshot against the previous commit: every emitted
file identical in all 12 runs; the runs with a fake answering LLM unchanged; in the stand-in run,
each untranslated calculation's WARNING ("no LLM configured") became the ERROR a failed
translation already reported ("could not produce valid DAX"). The architecture diagram's test
caught the stale `flag_untranslated` node before anything else did.

**For the merge of `firstpass/loop`.** That branch still has `--no-llm` paths in
`scripts/fidelity.py` and builds `MigrationContext()` without a model in new tests; after the
merge they need `NoAnswerChat`, as here.

---

## 2026-12-01 — The architecture diagram is drawn from a spec, and tested against the code

**Why (the user's).** The diagram in `docs/architecture.html` is how the owner follows where the
architecture is going and gives feedback on design choices. The hand-drawn SVG had stopped doing
that job: four kinds of dashed line in similar colours (routes, LLM calls, external tools,
optional steps) couldn't be told apart, and it showed neither what a node reads and writes nor
which tools it uses.

**Decision.**
- *Two kinds of line only:* solid for "always the next node", dashed blue with a named pill for a
  router's decision. Tools are no longer lines but labelled badges on the nodes, coloured by
  family (LLM, Microsoft's Power BI tools, Tableau, local).
- *Each node opens a panel:* what it does, the state fields it reads and writes, the settings it
  uses, each tool and what for, where it goes next and when, what happens when it can't, its
  code. A state field traces its writers and readers through the graph; a tool lights up the
  nodes that use it. A table lists every state field and every setting with their users.
- *The graph is drawn by a script from a JSON spec in the page*, and
  `tests/test_architecture_doc.py` holds the spec to the code: the nodes and named routes equal
  `build_graph()`'s, every `MigrationState` field and `MigrationContext` setting is described,
  each node's reads equal what its function (and the helpers it calls) reads from `state`, its
  writes cover every key it returns, and every file it names exists. The first run of the reads
  check passed with exact equality, so the panels are as accurate as the code at this commit.

**Verified** by rendering with headless Edge (no Playwright browser here): light, dark, a node
selected, and phone width (the diagram scrolls in its frame; the page doesn't).

---

## 2026-12-01 — Step 4.5: the agent edits the model; Desktop is reopened when it changes

**Why.** After 4.4b, most of what the agent reported it couldn't fix needed the model: a column
for a dimension calculation the first pass made a measure (Book1's `Order Profitable?`, so the
colour split was dropped), a date level (`Order Date:month`), calculations left untranslated.

**What the spikes found (Desktop 2.160, Book1; throwaway scripts).**
- *`powerbi-desktop reload` re-reads the report, never the model.* A measure and a calculated
  column added to `Orders.tmdl` on disk, then a reload: the data stayed loaded, and the engine
  answered "Column 'Spike Year' … cannot be found". The Bridge has no other command for it
  (status, manifest, open, reload, screenshot; no save).
- *The Authoring MCP server can't push a TMDL folder into a running Desktop either.*
  `ImportFromTmdlFolder` makes an offline copy; live edits go object by object (`measure_operations`
  / `column_operations`), which would make Desktop's model a second copy to keep in step.
- *Reopening shows the model on disk:* 39 s to open plus 16 s to refresh Book1. A hand-written
  measure and calculated column loaded, the column computed.
- *A DAX query can define measures and columns (`DEFINE MEASURE` / `DEFINE COLUMN`) and the
  engine checks them,* together, a column even when it uses another new column. Two traps: the
  engine skips a defined **column** the query doesn't use (an unused broken measure is still
  caught), and a column can't be defined under a name the model already has ("Column name …
  was already used"). Book1's dimension calculation as a column,
  `CALCULATE(SUM(Profit), ALLEXCEPT(Orders, Orders[Order ID])) > 0`, gave 7,942 True and 2,252
  False rows.

**Decision.** The TMDL files stay the only source of truth, as the PBIR files are since 4.4b; the
agent edits them, validators answer, git commits or reverts. Rejected: live edits through the MCP
server mirrored to disk, because a revert would have to be replayed against Desktop object by
object, and evidence from a Desktop that drifted from the files would be wrong without anyone
knowing.
- *One object at a time* (`refine/model_files.py`): `write_model_object(table, tmdl)` takes one
  measure or calculated column and replaces the object of that name in place, or adds it before
  the partition; a measure may become a column and back (how a dimension calculation is fixed).
  Data columns, partitions, relationships and tables are refused. Tables are found by the name
  their file declares. Writes are textual, so a kept change diffs only its own lines: the first
  model edit no longer needs the baseline normalised through Microsoft's serializer (step 0's
  worry). Unlike the report, whose files are written whole, a table file also holds its source
  query, which the agent has no reason to touch.
- *Every model save is checked*: the TMDL validator, the reference check, and with Desktop open
  the engine on what changed since the last commit (`validate/model_engine.check_definitions`:
  every new object defined *and referenced* in one query; a changed column, or a measure becoming
  a column, under a stand-in name; one query per object only when the joint one fails, to say
  which is wrong).
- *`sync_desktop`, a node*: the state records a fingerprint of the model Desktop loaded. When the
  files differ (the agent changed the model, before its review; a refused model change was
  reverted, after it) the routes `[sync]` reopen Desktop on the files and refresh. A failed
  refresh is not a crash but a finding (`(model)::validator: engine: data refresh`) that the
  existing "nothing that passed may fail" rule refuses. Reports-only changes still just reload.
- *The engine is a validator of the whole model*: on every open, each measure is checked
  (`model_health`), so a change that breaks a measure another page uses is refused like any new
  validator error. After a model change the review re-asks every page's data facts, not just
  the edited one.
- *Desktop opens without screenshots too (the user's call):* the engine check, data facts and
  the refresh test are evidence of their own; screenshots only decide which pages get a picture.
- `fidelity/project.py` reads calculated columns and declared table names: the loop branch
  (`firstpass/loop`) had made the same change for its group columns; the file was copied from
  there byte for byte, so the merge has nothing to reconcile.

**Verified.** 263 tests pass, ruff clean; first-pass output IDENTICAL (snapshot, 12 runs). A
scripted graph test (`test_model_changes_are_checked_by_the_engine_and_reviewed_on_a_reopened_desktop`)
pins the path: the column replacing the measure and bound as `Series` is kept after a reopen; a
column that breaks the refresh is refused, and Desktop is reopened on the reverted model.
**Real Book1 run** (Azure model, Desktop, the user's screenshots; the second attempt, after the
hang below):

| | First pass | Refined |
|---|---|---|
| Oracle (`samples/Book1/expected.toml`) | 57/64 (89%) | 59/64 (92%) |
| Derived checks | 44/50 | 46/50 |
| Failing checks and validator errors (the run's own count) | 6 | 4 |
| Agent attempts kept | | 3 of 6 |

Nothing that passed broke. Fixed: the profitable/unprofitable split on both area charts; the
agent replaced the `Order Profitable?` measure with a calculated column and bound it as `Series`,
the review was held on a Desktop reopened on the new model (`sync_desktop`, 48 s), and the second
page reused the committed column with no reopen. Refused twice: the map (filled-map layer; the
known gap). Kept on its retry: a colour gradient on the tooltip sheet's bars.

**Not fixed, and why: the checks can't see a date level made as a column.** The agent added
`DATE(YEAR('Orders'[Order Date]), MONTH('Orders'[Order Date]), 1)` as a calculated column and
bound it, as the new prompt suggests, so the charts are monthly. But a derived or oracle check
recognises `Order Date:month` only as Power BI's date hierarchy (a `HierarchyLevel` reference),
and the agent named its column "Order Date:month", copying the check's own spelling, which the
check rightly doesn't take for a date level. Open question in BACKLOG: which form should a date
level take, and should the checks accept the other one.

**Found on the way: a stuck Desktop could hang a run forever.** In the first real run, the
review's `reload` (right after `sync_desktop` had reopened Desktop on the agent's model change)
left Desktop on "loading project"; every Bridge call then answered "Host is not ready to accept
operations", and the run waited half an hour past the call's 300 s timeout. Two faults:
- *Our timeout didn't work on Windows.* An npm shim runs as `cmd /c` → `node`;
  `subprocess.run(timeout=...)` killed only `cmd` and then waited for output pipes `node` still
  held. `toolchain.run_tool` now ends the whole process tree (`taskkill /T`) and returns; the
  Bridge and `powerbi-report-author` both go through it.
- *Nothing recovered from a stuck Desktop.* A failed reload now makes the review forget which
  model Desktop shows, so the existing `[sync]` route reopens it on the files before the next
  page. The review also no longer reloads right after `sync_desktop`, which has just opened
  Desktop on the files.
The hang itself didn't reproduce: the same project, opened, refreshed, queried and reloaded in
the same order, reloaded in 5 s. The first-pass loop was rendering with its own Desktop at the
time; whether that matters is open (BACKLOG).

---

## 2026-11-30 — What a screenshot can be trusted for: settled pictures, and data facts

**Why.** Screenshots are going to be the fidelity feedback for an unsupervised first-pass loop
and for the refiner's review, so a picture must not say something false. Book1's map page came
out two ways: no map tiles, and tiles with no data marks.

**Two different causes, found by measuring.**
- *No marks:* the map's measure (`profit ratio`) was an untranslated calculation, written as
  `BLANK()`. The picture was right; nothing told the judge why the map was empty. With the
  measure written by hand, the map plotted its bubbles.
- *No tiles:* Desktop reports a page ready to capture before an Azure Map has finished. 8
  captures 5 s apart changed 6–24 % of the pixels between consecutive shots (tiles streaming
  in, the map panning to fit its data). The Bridge's snapshot is one call into Desktop, with no
  option to wait longer. Ordinary pages are stable: the same page captured in two different
  Desktops differed by 0.00 %.

**Decision (the user's): judge a picture only once two captures in a row agree.** Not a longer
fixed delay, and not changing the map's own settings (turning auto-zoom off was considered and
rejected: then t2pbi would have to choose the map's view). `desktop.capture.capture_settled`
captures until two consecutive shots differ by under 0.5 % of their pixels (a pixel counts as
changed past 16 grey levels), at most 5 shots; the page is otherwise **unsettled**. An unsettled
page isn't judged anywhere: `refine.pictures.judge_page` returns "not judged" (so the review
decides on checks alone, as without Desktop), and `scripts/fidelity.py --render` skips it. The
Bridge's one-shot `screenshot-all` is gone. Cost: one extra capture per page (about 5 s).
Needs Pillow (a new dependency).

**And the data says what a picture can't: `fidelity.data`.** For every visual, one DAX query
counts, per value, the visual's groups with a non-blank value (`COUNTROWS(SUMMARIZECOLUMNS(<its
columns>, "x", <value>))`); zero is a fact: "shows no data for profit ratio: it is blank for
every Country/Region, State/Province", plus "a placeholder (BLANK()) for an untranslated
calculation" when that's why. These facts go to the judge (to trust over the picture), onto the
work list (source `data`), and into the review like the derived checks: a change that empties a
visual is refused, one that gives it data counts as a fix. The review re-asks only the edited
page; other pages' facts carry over (the agent edits one page), and if the engine can't be asked
the page's facts stay as they were, so nothing counts as fixed by not looking. Visual and page
filters aren't applied, and a visual whose query fails is skipped (the validators own broken
references).

**Verified in Desktop** on Book1: without the LLM, the facts named exactly the three untranslated
measures on every visual showing them, and nothing else (10 visuals in 0.5 s); every page settled
(the empty map on its third capture). With `profit ratio` written by hand, its facts went away;
the map page stayed unsettled (28 % still moving after 5 captures), and so did the dashboard
showing the same map (3 %). So **pages with a map currently get no picture verdict** (BACKLOG,
with the follow-up: find where the page moves and, if it's one visual, judge around it).

## 2026-11-30 — Several Power BI Desktops at once: each run finds its own

**Why now.** Two Claude Code sessions are going to work side by side (a first-pass improvement
loop and refiner development, on two git worktrees), each opening Power BI Desktop. The question
was whether each could have a Desktop of its own.

**Desktop itself: yes.** Checked with two Desktops open together on two copies of Book1 (same
file name, same window title): each Desktop has its own bridge pipe
(`\\.\pipe\pbi-desktop-bridge-<pid>`), its own Analysis Services engine (`msmdsrv`, a child
process of that Desktop, on its own port), its own data (10,194 rows each after a refresh) and
its own screenshots. Overlapping windows don't matter: the bridge has Desktop render the page.

**t2pbi: no, three ways, now fixed.**
1. The bridge CLI's `open` launches Desktop, then reports *the first Desktop it can connect to*
   (`findBridge` with no pid). With one already open, that's the other one: in every trial
   `open b` returned `a`'s pid. `bridge.open_report` now ignores that pid. Its Desktop is the one
   with a **new pipe** (absent before the launch) whose `status --pid` shows **this run's project
   file** open. Every run writes to its own folder, so the path is unique even when the names
   aren't. `open_report` now also waits until that Desktop is ready (`wait_ready` is gone).
2. The data refresh found its engine by **window title**, so two Desktops showing "Book1" failed
   with "found 2". The bridge's `status` was supposed to give the engine's port (`serverName`),
   but Desktop 2.160 omits it. So `ModelingServer.connect_desktop(desktop_pid)` takes the
   Authoring MCP's `ListLocalInstances` (engine process id and port) and picks the engine whose
   **parent process** is that Desktop (`bridge.child_processes`, from `Win32_Process`).
3. The dangerous one. After the wrong pid from (1), waiting timed out and the run closed "its"
   Desktop by that pid: **another run's Desktop**. Its own stayed open. It happened in the first
   trial. Now a run closes only a Desktop it identified as above, or, on a timeout, the process it
   launched itself (`launchedProcessId`).

**Verified** with two `desktop_session`s started at the same moment, in two threads, on the two
copies: each got its own Desktop (with its own folder's project open), refreshed 10,194 rows,
screenshotted all 6 pages, and closed only its own. Unit tests replay the recorded bridge and MCP
answers (`tests/test_desktop_instances.py`).

**Seen on the way:** the map page's screenshot came out with no map tiles in one Desktop and with
tiles but no data in the other, in both trials (BACKLOG: screenshots of map pages).

## 2026-11-27 — A packaged workbook's data: extracts unpacked to CSV, opt-in

**Decision (the user's): opt-in, off by default.** In client work the input is a workbook
whose connection names the client's live source (SQL Server, Snowflake, a file share), and the
migrated report must keep refreshing from it. A CSV snapshot of an extract never refreshes;
swapping it in by default would make the output worse. So the graph routes
`ingest → [packaged_data] unpack_extracts → map_model` only when
`MigrationContext.use_packaged_data` is set (`--use-packaged-data`), and otherwise
`[source_connections] → map_model` keeps the workbook's own connections, as before. It stays a
graph node rather than a separate script: the graph is the only runner, and a script rewriting the
output afterwards would be a second, untested path. When a package carries an extract and the
option is off, `ingest` says so in an INFO line. On for development (`scripts/fidelity.py`: the
corpus's sources are unreachable, so its extracts are all the data there is) and for a preview
when a client's source can't be reached.

**The problem (reported by the user).** The migrated Australian Skills report refreshed with
"Could not find a part of the path 'C:\Users\eugye\Desktop\skills-demand-tracker\output\'".
A `.twbx` from Tableau Public carries its data only as a Hyper extract (`Data/…/*.hyper`); its
connection still names the Excel or CSV file on its author's machine, and t2pbi copied that path
into the model. The loader read the `.twb` out of the package and ignored the rest. Every corpus
score so far was structural, which is why nothing had caught it.

**What was built.**
- *Parser:* `TableauDatasource.extract` records the extract (the `.hyper` path inside the
  package and its tables in schema `Extract`), from an enabled `<extract>` element or from a
  datasource that connects to the `.hyper` file directly (a published extract). For the latter,
  the `[Extract].[Extract]` relation is now kept: it used to be skipped as a "shadow copy",
  which left Medical Device Sales with no relation and an empty-table stub.
- *A graph node, `unpack_extracts`* (ingest → unpack_extracts → map_model): for a `.twbx`
  whose package holds the extract, Hyper's own `COPY … TO … WITH (FORMAT csv, HEADER)` writes
  each table to `<out>/data/<datasource>__<table>.csv` (Australian Skills: 773,955 rows, 98 MB, in
  about a second; ISO dates). Uses Tableau's Hyper API (`tableauhyperapi`, Apache-2.0, the new
  `extract` extra) with `Telemetry.DO_NOT_SEND_USAGE_DATA_TO_TABLEAU`. Without the package: a
  WARNING saying why and how to install it, and the workbook's own connections stay. A `.twb` is
  never touched (Book1's extract names a temp file; its Excel source is what counts).
- *`map_model`* loads a table from its CSV: the extract table named after its logical table
  (`Orders_<32 hex>` for `Orders`), or the only one for a one-table source. Columns match the
  header by source name, then display name. A column the file lacks stays in the model, empty
  (`Table.AddColumn … each null`), with a warning, so its visuals don't break.
- *The project's `.gitignore` excludes `/data/`:* it's the workbook's data, a client's for a
  client workbook, so committing it is a decision, not a default. The refinement workspace
  tracks project files only, so it never commits it either.

**Found on the way.**
- *Re-added relationship keys loaded the wrong column.* Tableau renames a column shared by two
  logical tables ("Order ID (Returns)"); when that key is hidden, `_ensure_key_column` added it
  back with the Tableau name as its source column. It's "Order ID" in the source, so it loaded
  blank and Desktop refused the refresh: "contains blank values … not allowed for columns on the
  one side of a many-to-one relationship". The parser already knew the source name
  (`column_origins`); it's now used. The same bug applied to a workbook's own Excel source.
- *External tools' output was decoded with the Windows code page (cp1252).* The Desktop Bridge
  crashed on Superstore Analysis, whose author worked in Chinese. The same latent bug was in the
  PBIR validator wrapper, where an undecodable output reads as "tool not installed", so
  validation would have been skipped silently; and in the TMDL validator and git wrappers. All
  four now decode UTF-8 with replacement.

**Verified in Power BI Desktop** (open, refresh through the Authoring MCP, `COUNTROWS` per
table): every table of all five corpus workbooks has exactly the extract's row count.

| Workbook | Tables | Rows after refresh = rows in the extract |
|---|---|---|
| Australian Skills | 1 | 773,955 |
| Superstore Business | 3, with relationships | 10,194 / 4 / 296 |
| Medical Device Sales | 1 (an empty stub before) | 71,246 |
| HR Attrition | 2 | 1,470 / 4 |
| Superstore Analysis | 1 | 9,994 |

227 tests pass (new: unpacking a package built in the test with the Hyper API; no Hyper API;
a `.twb` untouched; an extract-only datasource; re-added key columns). On the committed samples
the only output change is the `.gitignore` line.

**Not yet:** an extract that stores a multi-table source flattened into one table (a warning;
the workbook's own connection is kept), and the CSV path is absolute, so moving the project
folder means repointing it.

---

## 2026-11-27 — A local corpus of real workbooks, and the general bugs it found

**Why.** Every rule so far was checked on Book1 alone. The user downloaded five Tableau Public
workbooks (HR attrition, medical device sales, two Superstore dashboards, an Australian skills
tracker: 95 sheets, 13 dashboards). They live in `samples/local/<name>/`, gitignored: the
repository is public and the workbooks belong to their authors.
`python scripts/fidelity.py --local` migrates each one (both validators on) and scores it on the
derived checks; no oracle needed. The failures are grouped by kind across the corpus.

**Where the time went:** the first run scored 483/907 (53%), against Book1's 88%. Every fix
below is a general one, found by a pattern across workbooks, not a workbook-specific patch:

| Fix | Corpus derived checks | Validator errors |
|---|---|---|
| (start) | 483/907 | 19 |
| Fields with display names resolved | 529/907 | 19 |
| Cards, scatter plots, never a chart without its required roles | 700/907 | 0 |
| Column-instance parser: instance numbers, table calcs, visual totals | 714/903 | 0 |
| Pie and treemap rules | 741/903 (82%) | 0 |

- *Display names (the largest bug).* The model mapper names columns by caption ("Job Ads"),
  but shelves, formulas and the derived checks use internal names (`job_ads`). The visual
  mapper didn't map between them, so a field with a caption was silently dropped. That's any
  CSV source, since Tableau tidies the names, and any field an author renamed. Book1 never
  showed it because its Excel columns have no captions. `TableauWorkbook.display_names()` is
  now the one internal → shown map, used by the visual mapper, the derived checks, the agent's
  facts, and the DAX translator's schema (formulas reference `[job_ads]` and
  `[Calculation_1862…]`, and the prompt now says what those are called in the model).
- *Charts without their required roles.* A measure against a measure, or measures alone, went
  to the column-chart rule and came out with no `Category`, which Microsoft's validator
  rejects: 19 errors in four of five workbooks. New rules: measures on both Rows and Columns
  with no dimension there → `scatterChart` (Detail → Category, Colour → Series, Size → Size;
  Automatic, Circle and Shape marks). Measures with no dimension anywhere, including a KPI
  sheet's Text/Label encodings → `cardVisual`. A safety net after the catalog check: a visual
  still missing a required role (from any rule, or the LLM router) falls back to a card
  (measures alone) or a table, with a warning, so an invalid visual is never written.
- *The column-instance parser read only `agg:field:type`.* Tableau also writes an instance
  number (`usr:Calc_1:qk:7`, the same field placed twice), a quick table calculation in front
  (`pcto:sum:Sales:qk`, percent of total) and a visual-total variant (`sum:X:vtmin:qk`). Each
  lost the field. `TableauFieldRef.table_calc` keeps the table calc; it isn't migrated yet.
- *Pie and treemap.* Pie mark: Colour → slices, Angle (`wedge-size`) → Y. Empty Rows and
  Columns with a Size measure and dimensions on the marks → `treemap`. Both sit before the
  table rule, which otherwise claims any sheet with empty shelves.

**Found on the way: the scores weren't stable** (HR Attrition 196, 198, 200, 204 on the same
code). The migration was deterministic (normalized output identical across runs), but the
checks found a hidden sheet's visual on a dashboard by its title, and HR's dashboard has four
sheets titled "A T T R I T I O N T R E N D". Which one matched depended on random folder names.
Fix: every visual records its Tableau sheet as a PBIR **annotation**
(`{"name": "t2pbi.sheet", "value": "<sheet>"}`). Microsoft documents annotations as name-value
pairs that Desktop ignores and external tools may use (learn.microsoft.com, "Power BI Desktop
project report folder"). The checks match by it, falling back to titles for projects without
it. The agent's file tools find a visual by it too (replacing the sheet → title map added
earlier), and its prompt says to keep `annotations`. Microsoft's validator accepts it on every
sample, and three corpus runs now score identically.

**What remains** (109 field failures, per the breakdown script): fields "not in the model at
all", mostly Tableau groups, sets (`io:` instances) and bins, which become nothing today;
dimension-role calculations (22) and date levels (12), which is 4.5; table calculations; and
sheets whose fields are untranslated calculations (they need a run with the model). Also
still to do: unpacking a `.twbx` extract into CSV, so these workbooks render with data.

**Verified.** 222 tests pass (new: column-instance forms, display names, cards, scatter, pie,
treemap, the fallback, annotations with repeated titles). On the committed samples the only
output change is the new annotation, and no report issue changed. Book1 still 57/64 oracle,
44/50 derived.

---

## 2026-11-27 — The agent's proven fixes become first-pass rules

**Why.** CLAUDE.md: deterministic code wherever the input answers the question. In the 4.4b run
the agent fixed, at 10 to 32 tool calls a page, things the workbook states outright. Each is now a
mapper rule, stated in Tableau's terms (mark type, shelf, the sheet's own settings), never in
Book1's names. The user asked that they stay general: t2pbi migrates any workbook. The agent
keeps only what the input can't answer.

**The rules** (`mapping/visual_mapper.py`, `mapping/model_mapper.py`):
- *Stacking, Tableau's default.* Area marks become `stackedAreaChart`; bars split by a colour
  dimension become stacked `columnChart` / `barChart` (plain bars stay clustered, which looks the
  same). Lines never stack. An explicit "Stack Marks: Off" isn't read yet, because its XML form
  isn't documented (BACKLOG).
- *Title:* the static part of the sheet's custom title (the parser already read it in 4.1);
  dynamic field inserts are left out.
- *Tooltip shelf:* its measures go in `Tooltips`. Power BI tooltips take measures, so dimensions
  there are left out.
- *Sort:* the sheet's own sort when it names a field the visual shows. Otherwise Tableau's
  default, the axis dimension in its own order (alphabetical, or by date), where the old code
  always sorted by the first measure, descending. Maps get no default.
- *Row counts:* Tableau's built-in "<table> (Count)" field (a `datatype='table'` column named
  `<table>_<32 hex>`) became a `COUNTROWS('<table>')` measure, named as Tableau shows it, on the
  table named after the logical table, or the model's only table for a single-table source. The
  agent had used a Count of one column, which misses that column's blank rows. Recognising the
  field moved to `tableau_ir.counted_table`, shared with the derived checks: it says what the
  Tableau field *is*, not how the mapper renders it.
- *Viz in tooltip:* the embedded sheet's page is a hidden 320×240 report-page tooltip
  (`type: Tooltip`, `HiddenInViewMode`, `ActualSize`, `pageBinding`). The host's visual gets
  `visualTooltip` → that page; because the dashboard copies the host visual, every copy hovers.
  A host with several tooltip sheets links the first and warns (Power BI shows one per visual).

**Not promoted: the map.** The agent switched on the Azure Maps filled-map layer but left the
measure in `Size`, and the judge moved only 2 → 3. Colouring regions by a measure needs
conditional formatting JSON not yet verified in Desktop, and when a Tableau map is filled rather
than symbols isn't settled for `Automatic` marks (BACKLOG).

**Found on the way.**
- *The agent had silently broken a link.* Its last change on the map rewrote
  `visualContainerObjects` without the tooltip link it had set in an earlier commit, and the
  review kept it, because no check verified the link. New derived check `tooltip-link[<host>]`:
  the host's visual, found where Tableau viewers see it, must name the tooltip page
  (`fidelity.project.Visual.tooltip_page`, `SheetExpectation.tooltip_hosts`, also settable in an
  oracle).
- *Problems name sheets, visuals show titles.* With custom titles, "visual 'Key Performance
  Indicators'" no longer matched the visual titled "Executive Overview - Profitability".
  `ReportFiles` now takes each sheet's expected title, so the agent's tools find a visual by its
  sheet too, and the page overview labels each visual with its sheet.

**Verified.** Book1's first pass, no model calls: oracle 45/63 → 57/64 (89%; 4.4b's agent run
reached 56/63), derived 34/49 → 44/50. Every remaining failure is model-side (month date level,
the colour split: 4.5). Eleven known gaps were removed from `samples/Book1/expected.toml`, the
ratchet working. Snapshot: only Book1 and Book1_hidden output changed (superstore and sales_sql
have no charts, so they don't exercise these rules; synthetic sheets in `tests/test_visuals.py`
cover each rule apart from Book1). Both Microsoft validators pass on every sample. The scripted
loop tests now undo some first-pass fixes (`first_pass_without`) to keep work for the agent.
207 tests pass.

---

## 2026-11-27 — Validator errors are work for the agent; the gate compares before and after

**The gap (the user's question).** The agent's work list was built from derived checks, page
issues from the mapper (`visual`, `dashboard`) and untranslated calculations. Validator errors
(Microsoft's PBIR and TMDL checkers, and the reference check) were reported but never handed to
the agent. Worse, the review gate's first rule was absolute ("validators reject it" on any
error), so one error left by the first pass would have refused every change on every page,
including one that fixed it. It never showed only because every sample's first pass is
validator-clean, which CI checks.

**Decision.**
- *Validator errors are failures like the derived checks.* `review.validator_failures` keys
  each one by its page: `"<page>::validator: <where>: <what>"`. Reference-check problems carry
  their file. Microsoft's diagnostics carry the file path, which maps to its page folder (the
  absolute path is dropped from the message, so keys are stable). TMDL errors go under
  `(model)`. `assess`, `check_page` and `review_item` merge these into the same failure map as
  the derived checks, so one rule judges both: nothing that passed may fail now (a new
  validator error is refused, worded "validators reject it"), and a fixed validator error on the
  page counts as a target fixed.
- *They're on the work list,* as `validator` problems on their page. Model errors aren't, since
  the agent can't edit the model yet; the gate still refuses a change that adds one.
- *Answering the open decision "should validation errors stop the run?": no.* The project is
  always written, because a partial migration that opens beats none. The CLI now exits 1 when
  errors remain (`MigrationResult.errors`). After refinement the validators' first-pass issues
  are replaced by `failing_checks`, which is current after every review, so an error the agent
  fixed no longer counts.

**Verified.** New end-to-end tests make the first pass write a misspelt field. The reference
error reaches the agent's brief, a fix is kept with the validator error among its reasons, and
`errors` ends empty. When the agent leaves it, the error is in `errors` at the end. 201 tests
pass; output IDENTICAL (snapshot); every sample's CLI run exits 0.

---

## 2026-11-27 — Watching a run: a live log, and opt-in traces in a local Phoenix

**Why.** A real `--refine` run on Book1 takes about 20 minutes and printed nothing until the end;
the only way to follow it was the output folder's git log.

**Two layers.**
- *A live log, always on* (`--quiet` turns it off), in `observe/live.py`. It's a LangChain
  callback handler that `migrate()` passes in the graph's `config["callbacks"]`, taken from
  `MigrationContext.callbacks` (context, not state: it's a client, not data). LangGraph hands it
  every event, including those from inside a node. A probe of a scripted run showed how to tell
  them apart: a graph step is a chain whose name equals its `langgraph_node` with no
  `checkpoint_ns`; a router has another name; a call inside a step carries
  `"<step>:<id>"` as its `checkpoint_ns`. It prints each step, the agent's model calls against
  the budget, each tool call (a whole visual.json shown by its size), save results, the refine
  issues as they're produced, and per-step time and tokens. It writes to stderr in plain ASCII
  (the Windows console's cp1252 couldn't print ▶ or ✓; the first version lost those lines), and
  replaces any character the console can't show. A printing error never stops a run.
- *Traces in Arize Phoenix, opt-in* (`T2PBI_PHOENIX=true`), in `observe/phoenix.py`.
  OpenInference's LangChain instrumentation sends every step, model call (prompt, images,
  answer, tokens) and tool call as OpenTelemetry spans; a scripted run produced 50, with the
  graph and agent structure. It's skipped with a message when the `trace` extra isn't installed
  or no server listens.

**Why Phoenix, not LangSmith or Langfuse.** Traces carry everything the model saw (prompts,
report JSON, Tableau and Power BI screenshots), which is client data for a client workbook, and
model data has so far gone only to the user's own Azure tenant.
- LangSmith is the easiest (environment variables only), but it's LangChain's cloud;
  self-hosting is enterprise-only.
- Langfuse self-hosts for free but needs Docker, which isn't installed here (and Docker Desktop
  needs a paid licence in large companies).
- Phoenix is a `pip install` and runs locally. Both Phoenix and Langfuse take OpenTelemetry, so
  moving to a shared Langfuse later is cheap.

**Found on the way: Phoenix's server sends usage telemetry by default.** Its config documents
FullStory session recording and Scarf pixels in the web UI, on unless `PHOENIX_TELEMETRY_ENABLED`
is false. Session recording of a UI that displays traces would defeat keeping them local.
`scripts/phoenix_server.py` always starts it with `PHOENIX_TELEMETRY_ENABLED=false` and
`PHOENIX_ALLOW_EXTERNAL_RESOURCES=false`, on 127.0.0.1, with its database in `out/phoenix/`.
Its boot message confirmed "Telemetry: Disabled".

**Verified.** 198 tests pass (the `trace` extra moved `langchain-core` to 1.6.0; nothing broke);
output IDENTICAL (snapshot); a scripted refinement printed the log above and landed as 50 spans
in Phoenix's `t2pbi` project.

---

## 2026-11-27 — Step 4.4b: the agent edits PBIR JSON directly (typed edits removed)

**Decision (the user's).** This reverses 4.3's "typed edits, not free-form JSON patches". The
agent now edits the report the way Microsoft's report-authoring tooling is meant to be used: it
reads a `page.json` or `visual.json`, looks up what it needs with `powerbi-report-author`
(`catalog describe` for roles, `formatting` for properties, `expr encode` for literals), and saves
the file whole. Every save is validated and the errors go back to it to repair. The typed edits
(`refine/edits.py`, about 300 lines, with a tool per kind of change) are deleted rather than kept
alongside. The user didn't want an A/B comparison.

**Why.** Typed tools cover only what we wrote a tool for (type, field, title, sort, tooltip page),
so every new kind of fix (formatting, layout, filters, conditional colours) meant more code.
Microsoft's CLI has no edit commands by design: its lookups are documentation for an agent that
writes the JSON itself. Current models write that JSON well, given the shapes and a validator to
answer to.

**What made it safe enough: closing the validator's gaps first.** A probe on a migrated Book1 copy
with three planted mistakes:
- an unknown role was an error with file and JSON path;
- a misspelled visual type was only a warning, since it might be a custom visual;
- a column that doesn't exist (`Orders[Proffit]`) wasn't reported at all, because the validator
  never opens the semantic model (known since step 0).

The new `validate/report_refs.py` walks every page and visual file and checks every `Column`,
`Measure` and date-hierarchy column against the model's tables, columns and measures. It
resolves filter aliases (`From` / `Source`), reports a measure referenced as a column and vice
versa, and suggests near names ("did you mean 'Profit'?"). It also makes unknown visual types
and the retiring `map` / `filledMap` errors; the latter guard used to sit in the typed
`set_visual_type`. It runs in `validate_pbir` (first pass), in every save, in `check_page` and
in the review. All four samples' first-pass output is clean; the 4.4 run's output it flags
(the `filledMap` the judge approved).

**Design choices.**
- *Saves aren't refused for being invalid.* An invalid save stays written and its errors are
  returned, so the agent can build a change over several saves (change the type, then rebind
  fields). If it finishes with errors, the review refuses and reverts the whole change. What
  *is* refused: invalid JSON, a non-object, renaming a page or visual, and new visual names that
  aren't plain identifiers.
- *Writes go to page and visual files only, on any page,* found by display name and visual
  name or title, never by a path from the agent. Any page is needed because a viz-in-tooltip
  link is set on the host page's visual; the review already refuses breaking any check
  anywhere. Pages aren't created or deleted; visuals can be created.
- *Files are re-serialized with indentation*, so every kept change is a readable git diff.
- *The system prompt carries the shapes our writer uses* (projection, aggregation codes,
  sort, title, tooltip page and link). It tells the agent to read before writing and look up
  rather than guess.
- *Budget 15 → 25 model calls per page*: read, save and repair cost calls. The agent's own
  recursion limit is set from the budget, so the budget is what stops a run.
- The scripted test model can compute a call's arguments from earlier tool results (read a file,
  write back an edited copy). The end-to-end loop test now builds the tooltip page from raw JSON
  (page settings plus the host visual's link), and the derived checks accept it as they did the
  typed tool's.

**Verified.** 194 tests pass; ruff clean; first-pass output IDENTICAL (snapshot). Real Book1 run
(LLM first pass vs `--refine`, user screenshots, Responses API), compared with 4.4's typed tools:

| | 4.4 typed tools | 4.4b direct JSON |
|---|---|---|
| Oracle (`samples/Book1/expected.toml`) | 45/63 → 52/63 (83%) | 45/63 → 56/63 (89%) |
| Derived checks | 34/49 → 40/49 | 34/49 → 43/49 |
| Failing derived checks | 15 → 9 | 15 → 6 |
| Agent runs kept | 5 of 8 | 6 of 8 |

It fixed what the typed tools couldn't express. The KPI row counts, which the typed `bind_field`
refused as "needs a model change", became count aggregations over a column (judge 3 → 9). On the
map it switched on the Azure Maps filled-map layer, a formatting setting. It also built the
tooltip page and its host link from raw JSON. The cost is effort: 10 to 32 tool calls per page,
about 20 minutes for the run, and the geography page hit the 25-call budget. Its partial change
was still checked and kept, with the judge at 2 → 3. The two refused attempts (dashboard, map)
were kept on their retry. What remains is model-side: the month date level and the
profitable/unprofitable colour split (4.5).

**Found on the way: the run needs the reasoning-model settings.** A first attempt without
`T2PBI_AZURE_OPENAI_TEMPERATURE=default` and `T2PBI_AZURE_OPENAI_RESPONSES_API=true` had every
call refused by Azure (temperature 0; tools on Chat Completions). It still completed, reporting
each refusal; nothing fell back silently. The settings belong in `.env`.

---

## 2026-11-27 — Which Tableau sheets become pages: what a viewer can open as a tab

**Before:** every worksheet became a page, and every dashboard became another page with copies
of its worksheets' visuals. A workbook built the usual way (worksheets assembled into a
dashboard, then "Hide All Sheets") came out with a page for each hidden worksheet that its
Tableau users never see as a tab.

**Decision (agreed with the user).** In Power BI terms a Tableau dashboard is a page and a
worksheet is a visual. A worksheet gets a page of its own only if a Tableau viewer could open it
as a tab:
- visible: a page, whether or not a dashboard also shows it. When it's unclear whether a visible
  sheet is used, an extra page is cheap to delete and a missing one is work to rebuild. Choosing
  is a scoping question for the future wizard (BACKLOG);
- shown in another sheet's tooltip: a page, hidden or not, since it becomes the tooltip page;
- hidden and shown on a dashboard: no page, only its visual on the dashboard's page (INFO);
- hidden and on no dashboard (Tableau only lets a sheet used in a dashboard or story be hidden,
  and stories aren't migrated): a page with a warning, so nothing is lost.

**How Tableau records it,** checked on a workbook the user saved from Tableau Public 2026.2
(`samples/Book1_hidden/`): on the sheet's window, not the sheet,
`<windows><window class='worksheet' hidden='true' name='Sales by Category'>`. A web search found
it in neither Tableau's help nor community posts (its published XSDs weren't checked), so the
fixture is the evidence.
"Hide All Sheets" left the viz-in-tooltip sheet visible: it isn't on the dashboard.

**Design choices.**
- *The derived checks state the rule themselves, not by calling the mapper* (as for tooltip
  pages): a mapper bug must not hide from the checks that measure it. A hidden sheet's checks
  (fields, title, sort) look for its visual on the dashboard page, found like the dashboard's
  `contains` check finds it, by sheet name or expected title. Two new checks: `visual` (it's
  there) and `no-own-page` (no extra page). Book1's output, scored by Book1_hidden's rule, fails
  `no-own-page` four times, which is what the old mapper did.
- *A check carries the page it looked at* (`CheckResult.page`). The gate and the work list key
  on that page, and the check names the visual: `visual 'Sales by Category':
  fields[Order Date:month]`, so two sheets' checks on one dashboard stay apart and the agent
  knows which visual to fix. On a dashboard page the agent's brief also gets the Tableau facts of
  the hidden sheets shown there, since they appear nowhere else.
- *Only pages are judged.* Screenshots are still matched against every sheet name, so a hidden
  sheet's folder isn't reported as misnamed, but it's set aside: there's no page to compare.
- A hidden sheet on two dashboards is checked on the first one only.

**Verified.** Book1_hidden: 2 pages (dashboard + tooltip page), the dashboard still shows all
four visuals, and every `page`, `visual` and `no-own-page` check passes; Book1's known month gap
is now found on the dashboard's copy. Book1, superstore and sales_sql output is unchanged
(snapshot: the only differences are the three new Book1_hidden runs), and Book1 still scores
45/63 oracle and 34/49 derived. Full suite 189 passed.

---

## 2026-11-27 — Samples: one folder per workbook, one screenshot folder per sheet

**Decision (the user's, choosing between layouts).** `samples/` was split by kind (`input/`
workbooks, `expected/` oracles, `reference/<workbook>/` screenshots). It's now one folder per
workbook: `samples/<name>/<name>.twb`, `expected.toml`, `README.md` and
`screenshots/<sheet>/*.png`. Screenshots are a folder per sheet that can hold several images,
all of which go to the visual judge and the agent as views of the same sheet.

**Why.**
- *It's the shape of a migration job.* What a user brings is one workbook and its pictures. A
  future front end with a setup wizard (BACKLOG) can list the sheets from the Tableau IR, ask
  for screenshots per sheet and write exactly this layout, so the graph won't change when it
  arrives.
- *A folder per sheet makes the pairing explicit and leaves room for more.* One picture can't
  always show everything the judge needs: a legend's labels, a hovered tooltip. Before, a second
  image for a sheet was an "ambiguous" error.
- *The pairing is still by name, matched loosely.* Windows forbids `:` in names, so "Tooltip:
  Profit Ratio by City" lives in `Tooltip_ Profit Ratio by City/`. A manifest file mapping sheets
  to files would be exact, but a person would have to write it by hand, and the wizard can write
  folders just as well. The run warns about the cases that would otherwise fail silently:
  folders named after no sheet, images outside a sheet's folder, two folders for one sheet.

**Also.** `build_brief` labelled every image `image/png`; it now shares `visual.image_block`
with the judge, so JPEG screenshots are sent with their own type. Deleted, as unused and
untracked: `reference_pbip/` (closes its BACKLOG open question), `out2/`, `out_book1/`, an empty
`samples/tableau examples/` and old spike runs in `out/`.

**Verified.** Files moved with `git mv`, so history follows. Tests rewritten for the layout
(several images per sheet, an empty folder, misnamed folders, loose files, the judge's labels and
image types). `scripts/fidelity.py` still scores Book1 45/63. The snapshot is IDENTICAL: the
workbook's location doesn't reach the output.

---

## 2026-11-27 — The visual judge uses only the user's screenshots (thumbnails dropped)

**Decision (the user's):** a page is compared with a picture only if the user gave a screenshot
of its Tableau sheet. The thumbnails Tableau embeds in a workbook are no longer a fallback, in the
refinement loop or in `scripts/fidelity.py --render`. This reverses "embedded thumbnails are good
enough to judge" (2026-11-25, step 0).

**Why.** The thumbnails are at most 192px (Book1's KPI one is 192×64). At that size the model can
tell the chart type and the layout, which is what step 0 checked, but not titles, axis labels,
legends or the date level, which are half of the rubric. Since 4.4 the judge's score is part of
the review gate: an item whose only problems come from the judge is kept only if the score rises,
and any change is refused if it drops. A reference too small to read would decide which agent
edits are kept, not just a number in a report.

**What changed.**
- `fidelity/references.match_screenshots(folder, sheets)` replaces `find_reference_image`. A
  sheet that two candidates match gets neither (which one is meant would be a guess), and
  screenshots that match no sheet are listed, since they're most likely misnamed. Without the
  thumbnail fallback, a misnamed file would otherwise silently mean "not judged". (Layout: the
  entry above.)
- `open_desktop` checks the screenshots first. With none given (`--reference-images`), Desktop
  isn't opened at all: it was only needed for pictures. Ambiguous and misnamed files are
  WARNINGs, and the INFO line names the pages that won't be compared. The check stays in the node,
  not in `route_desktop`, so the report can say why: a router can't add issues. That's the same
  split as a missing tool.
- `extract_thumbnails` is gone: nothing else used it.

**Verified.** New tests: without a folder, Desktop isn't launched; with one, only the pages that
have a screenshot get a reference; a folder with only an ambiguous pair and a misnamed file
doesn't launch Desktop. All six Book1 screenshots match their sheets, so the 4.4 results below
are unaffected. Non-refine output is unchanged (snapshot compare).

---

## 2026-11-26 — Step 4.4: the agent loop

`--refine` now runs the whole loop agreed in 4.2: `prepare_workspace` → [`desktop`]
`open_desktop` | [`checks_only`] → `assess` → [`work`] `pick_item` → `fix_item` → `review_item`
→ [`work`] back to `pick_item` | [`done`] `finalize_refine`. Every decision is a named route;
`tests/test_graph.py` pins them, and a scripted model drives the loop end to end in the tests
(kept, refused and reverted, kept on retry).

**Design choices.**
- *Desktop is opened once per run, not once per page.* `open_desktop` launches it through the
  Bridge, waits until the project is loaded, and refreshes the data through the Authoring MCP;
  then the MCP connection is closed and only the process id stays in the state (plain data, so
  the state stays serializable). Reviews reload the files (`powerbi-desktop reload`, data kept)
  and screenshot one page. `finalize_refine` closes Desktop; `migrate()` also closes, in a
  `finally`, any Desktop this process launched, so a node that raises can't leave one behind.
- *Pictures are a bonus, never a requirement.* No Bridge, no EULA, no user screenshot, Desktop
  failing to open, or `--no-desktop`: the run goes on with the checks alone (an INFO or WARNING
  says why). The `use_desktop` setting is a route (`route_desktop`), tool absence is handled in
  the node — the same split as the validators.
- *The agent: `langchain.agents.create_agent`, one fresh conversation per page.* LangGraph 1.x
  deprecated `langgraph.prebuilt.create_react_agent` in favour of it (to be removed in LangGraph
  2), so the new code starts on the supported API; `langchain` is a new dependency (1.4.1
  installs without moving `langchain-core` or `langgraph`). The budget is
  `ModelCallLimitMiddleware(exit_behavior="error")` — `max_agent_steps` model calls — rather than
  a recursion limit, so running out is a clear "stopped after N model calls" and whatever the
  agent changed still goes through the review.
- *The brief* is facts from the Tableau IR in the tools' own field-spec language (shelves,
  encodings, title, sort, viz-in-tooltip links), the page as it is now (`ReportEditor.overview`,
  every visual), the problems, the review's reasons on a retry, and — with Desktop — the Tableau
  picture and the current screenshot. Tools are bound to the one page; a refused edit comes back
  as `Refused: <why>` text the agent can act on. `check_page` lets it see, before finishing,
  what the review will see: its page's failing checks, checks it newly broke, validator errors.
- *The gate is deterministic and pure* (`review.judge_verdict`, unit-tested): validators clean, no
  passing check newly failing anywhere, at least one of the page's target checks now passing (or,
  for an item with only judge problems, the judge's score rising), and the judge's score not
  dropping by more than `JUDGE_TOLERANCE` = 1 — the judge is an LLM, and the same pair of images
  can score a point apart. Kept → one commit, message = the agent's own one-line summary plus the
  gate's reasons. Refused → `git` revert and the page goes back to the front of the list once,
  with the reasons in its brief.
- *Budgets*: `max_refine_items` agent runs (a retry counts), default 10. `migrate()` sets the
  graph's recursion limit from the budgets (the default 25 steps is too few once the loop runs).

**Found on the way.**
- *Re-running into the same output folder duplicated pages.* Page, visual and table folders get
  fresh names on every run, and `assemble_pbip` only wrote files, so a second run left the first
  run's folders behind (Book1: 6 pages, then 12). It now clears its own `<name>.Report/definition`
  and `<name>.SemanticModel/definition` first; Desktop's `.pbi` folders and anything else in the
  output folder are left alone. A test pins it.
- *Reasoning models take tool calls only on the Responses API.* The first real run reached every
  page, but Azure refused each agent call: "Function tools with reasoning_effort are not supported
  for this model in /v1/chat/completions". New setting `T2PBI_AZURE_OPENAI_RESPONSES_API=true`
  (needs API version 2025-03-01-preview or later). Its answers are lists of content blocks, not
  strings, so every reader of a model answer now goes through `llm.message_text`.
- *A model's several tool calls run on parallel threads.* The second real run had two agent runs
  end in `JSONDecodeError: Expecting value`: the model asked for several edits in one message,
  the agent's tool node ran them concurrently, and two edits of the same `visual.json` read each
  other's half-written file. The page's tools now share one lock. Reproduced in a test that fails
  with exactly that error when the lock is removed. (The review still did its job: the partial
  change was checked like any other, and kept because it fixed three checks.)

- *The judge approved a visual Microsoft is retiring.* In the final run, the agent made the
  geography page a `filledMap` instead of our `azureMap`; the item had only judge problems, the
  judge's score rose (2 → 4/10, shaded regions look more like Tableau), and the change was kept —
  while the hand-written oracle fails it. Microsoft has scheduled the Bing-based Map and Filled
  map for deprecation in favour of Azure Maps, whose filled-map layer draws shaded regions.
  `set_visual_type` now refuses `map` and `filledMap` with that reason, and the prompt says maps
  stay `azureMap`. Lesson: a judge-only item is the weakest evidence the gate accepts; rules the
  picture can't show belong in the tools.

**Verified.** Book1, the LLM first pass vs `--refine` (Desktop open, user screenshots as
references, Responses API), final run after the lock fix:

| | first pass | refined |
|---|---|---|
| Oracle (`samples/expected/Book1.toml`) | 45/63 (71%) | 52/63 (83%) |
| Derived checks (what the agent sees) | 34/49 | 40/49 |
| Failing derived checks | 15 | 9 |

Eight agent runs (six pages, two retries): five kept as commits, three refused — "Sales by
segment" twice because the judge's score fell 5 → 3 (the same change was kept on "Sales by
Category"; judge noise or the blank small-multiples panel, not investigated), "Executive Overview"
once for no measurable improvement, then kept on its retry. Judge scores on the kept pages: KPI
4 → 7, tooltip 7 → 8, geography 2 → 4, dashboard 3 → 4, Sales by Category 4 → 4. In the run
before, the PBIR validator caught an edit that left a required role empty and the review reverted
it. Everything the agent says it couldn't fix is model-side — the month date level, row counts,
the profitable/unprofitable colour split — which is 4.5. The map guard came after this run: the
geography change would now be refused (oracle count unchanged: one fail and one fixed gap cancel).

---

## 2026-11-26 — Step 4.3: the agent's edit tools

`refine/edits.py` is what the agent will be able to do to a report: describe a page, list the
model's fields, set the visual type, bind or remove a field, set the title, set the sort, and
turn a page into a hidden report-page tooltip linked from its host visual.

**Design choices.**
- *Typed edits, not free-form JSON patches.* *(Reversed 2026-11-27, step 4.4b: the agent now
  edits the JSON directly, every save validated.)* Every argument is checked before anything is
  written: visual types and role names against the visual catalog, fields against the model
  (columns and measures read from the TMDL), grouping-vs-measure role kinds, role capacities. A
  refusal is an `EditError` worded for the agent — what was wrong and what is allowed — so it can
  correct itself instead of producing a blank visual.
- *One JSON builder.* Projections, field expressions, literals and titles come from
  `emit/pbir_writer.py` (its helpers made public; output byte-identical), so an edited visual is
  shaped exactly like a freshly written one.
- *Shapes from Microsoft's tooling.* The tooltip link is the `visualTooltip` container object with
  `type` `'Canvas'` and `section` = the page's name, found with `powerbi-report-author formatting
  describe-object`; literal encodings checked with `expr encode`. The page side is `type: Tooltip`,
  `visibility: HiddenInViewMode`, a `pageBinding`, and Desktop's 320×240 tooltip canvas.
- *Edits only write files.* Keeping or undoing a change is the review step's decision (4.4).

**Verified.** On Book1, five edits fix exactly the six derived checks they target and break none,
and the edited report passes both of Microsoft's validators. Whether Desktop *renders* the new
tooltip page as intended isn't checked yet — 4.4's review renders every change.

**Not yet.** Date levels (`Order Date:month`) and row counts need a model change first (a column
or measure): 4.5. Found on the way: `expr encode` doesn't double an apostrophe in a string
literal, while our writer does — an open question in BACKLOG.

---

## 2026-11-26 — Step 4.2: the work list and the git workspace

**Shape agreed for the agent** (user, 2026-11-26): deterministic nodes hand the agent its work
and judge the result; the agent only proposes. `assess` → `pick_item` → `fix_item` (agent, one
page, fresh short conversation, typed tools) → `review_item` (validators and derived checks as
hard gates, the visual judge as a must-not-drop soft gate) → commit, or revert and retry once
with the reason — the same shape as the DAX repair loop, every loop a conditional edge.

**This increment** builds the first half. `t2pbi migrate --refine` (needs the LLM and
validation) adds, after `validate_pbir`, `prepare_workspace` → `assess`:

- *Workspace.* The output folder becomes a git repository; the first pass is the baseline
  commit. Only the project's own files are tracked (`<name>.pbip`, `.Report`, `.SemanticModel`,
  `.gitignore`) — never other files in the folder. Commits use a neutral `t2pbi` identity and
  `core.autocrlf=false`, passed per command so the user's git configuration is never touched, and
  every command refuses to run until the workspace's own `.git` exists, because otherwise git would
  happily act on an enclosing repository (in development, t2pbi's own).
- *Work list.* One item per page, not per check: fixes on one visual interact. Sources: derived
  checks, report issues for the page (an untranslated measure becomes a problem on every page that
  shows it), and, from 4.4, the visual judge. Pages with the most problems first.

On Book1 with the LLM: baseline commit of the project's 32 files, 15 problems on 4 pages. Until the
agent exists, `assess` writes the list into the report and the run ends.

---

## 2026-11-26 — Step 4 begins: expectations derived from the workbook (the agent's eyes)

**Decisions for step 4** (user, 2026-11-26): Book1's known gaps are the agent's training ground
(they'll move into the deterministic mapper over time, shrinking the agent's list to the long
tail); the work list comes from the report, the visual judge and checks derived from the
workbook; the agent is autonomous but every change is a reviewable git commit; it only runs with
`t2pbi migrate --refine`. Built in five increments; this is the first.

**What.** The parser now reads three things it ignored: custom titles (static text, with
`<Sheet Name>` filled in and field inserts listed separately), viz-in-tooltip links
(`<Sheet name="…">` in a sheet's tooltip text) and shelf sorts (`shelf-sort-v2`). The structural
scorer gained a `sort` check. `fidelity/derived.py` builds expectations for any workbook from the
Tableau IR alone: field **coverage** (every field on a shelf or encoding, with its aggregation or
date level), title, viz-in-tooltip, sort, and dashboard contents and slicers.

**Why coverage and not roles.** Deriving which role a field belongs in, or which visual type to
use, means re-implementing the mapper — and inheriting its blind spots, so its mistakes would
pass. Coverage is independent of those choices.

**Measured against the oracle.** On Book1 the derived expectations match `Book1.toml` on every
title, sheet kind, sort, dashboard content and slicer, and cover every field it places
(`tests/test_fidelity_derived.py`). On today's output they flag 15 failures — every known gap
except the two that are judgements, not coverage: area stacking and the map's colour-vs-size.
`scripts/fidelity.py --derived` prints that list; it's the agent's work list for a workbook
nobody wrote expectations for.

Book1's structural baseline is now **45/63 (71%)** (the new sort check is a known gap).

---

## 2026-11-26 — Fidelity steps 1b and 1c: numbers and pictures through Power BI Desktop

**What.** `scripts/fidelity.py --render` now also opens the migrated project in Power BI Desktop,
loads the data, checks the numbers and judges the pictures:

- `t2pbi/desktop/` drives Desktop: `bridge` (Desktop Bridge CLI: open, wait until ready,
  screenshot, close — the Store install is found by itself), `modeling` (Authoring MCP client:
  connect to Desktop's engine, refresh, DAX), `session` (both together; Desktop is always closed,
  even on errors). The agent's tools will reuse it.
- `fidelity/numeric.py` (1b): for each reference number in the expectations (`values`, written
  as Tableau displays them), the matching field bound in the emitted visual becomes a DAX
  expression; one query per sheet; compared at Tableau's displayed precision ("29" accepts
  28.5–29.5).
- `fidelity/visual.py` (1c): the model gets the Tableau image (the user's screenshot, else the
  embedded thumbnail; the fallback was dropped 2026-11-27) and the Desktop screenshot, and scores a fixed rubric (chart type, fields,
  date granularity, colour, layout, title) plus 0–10. One structured call per sheet.

**Results on Book1** (structural unchanged at 45/62):

| | numeric | visual (avg) |
|---|---|---|
| migrated without the LLM | 4/9 | 3.2/10 |
| migrated with the LLM (`--llm`) | 7/9 | 4.3/10 |

Every plain aggregation matched Tableau exactly at display precision; with the LLM, all three
translated calculations did too (Profit per order 28.67 → "29", Sales per Customer 2,908.17 →
"2,908", profit ratio 0.1256 → "0"). The two misses are the known count-of-table gap.

**What the judge is and isn't good for.** It confirmed the known gaps (missing colour split,
titles, unstacked areas, the tooltip page) and found one nobody had written down: the tooltip
bars are sorted the wrong way (Tableau ascending, ours descending). But it called the daily area
charts "monthly" in both runs — Power BI's axis labels are monthly even when the points are daily —
while flagging the same chart correctly once. Run-to-run it isn't fully consistent either. So it
stays advisory: good at "what's visibly different", not to be trusted on details the structural
and numeric layers check exactly.

**Two traps found building it.** `mcp>=1.30` let pip install 2.3, which renamed
`CallToolResult.isError` to `is_error`; both are handled now and the range is capped `<3`. And
the MCP server writes its whole startup log to stderr, now sent to `os.devnull` (it keeps its own
audit log on disk).

---

## 2026-11-26 — Settings in .env; reasoning models reject temperature 0; provider errors surfaced

**Settings.** Local settings and secrets live in a gitignored `.env` (template `.env.example`),
loaded by `config.load_env_file()` with `python-dotenv`; real environment variables win, and an
empty value means "default". Tests that check settings point `T2PBI_ENV_FILE` at nothing: the
first version of those tests silently read the developer's real `.env`.

**The constraint.** The first live call to the user's deployment (a newer reasoning model) failed
with *400 Unsupported value: 'temperature' does not support 0.0*: reasoning models (o-series,
gpt-5 family) accept only their default temperature, and the client always sent 0.
`T2PBI_AZURE_OPENAI_TEMPERATURE` now controls it: default `0` (most repeatable, fine for gpt-4o),
`default` to send none.

**The bigger problem it exposed.** The translator swallowed provider errors by design (a
migration must finish), but threw the reason away: the report said "Could not produce valid DAX"
and the repair loop told the model its answer was empty. `translate_calc` now returns the error
with the (absent) DAX, the graph carries it for one pass (`provider_errors`), and the ERROR
issue's detail says "The model call failed: …". The visual router still has the old behaviour
(BACKLOG).

**Verified** against the real deployment: the live translation test passes with
`temperature=default`, and given Book1's 192px "Sales by Category" thumbnail the model answered
"a small-multiple area chart with three panels and two colours" — correct, so step 1c's image
input works.

---

## 2026-11-25 — Step 3: every sample through both validators, in CI

**The gap it closes.** Tests that need an external tool skip when it's missing — right on a
laptop, dangerous everywhere else: a machine without .NET silently stopped checking the model, and
the PBIR validator only ever ran in a mocked graph test. A writer bug could pass the whole suite.

**What.** `tests/test_output_validation.py` migrates every sample through the real graph with both
validators on and fails on any validator error, or if either validator didn't actually run. Tool
requirements are declared with one marker, `@pytest.mark.external("<tool>")`, handled in
`conftest.py`: skip when missing, unless `T2PBI_REQUIRE_TOOLS=1`, which turns the skip into a
failure. CI sets it, so a broken CI setup shows up as red, not as quietly skipped tests.

**CI.** GitHub Actions on `windows-latest` (the platform t2pbi targets; TOM on Linux is
unverified), triggered by pushes to `main`, pull requests and manual runs. It installs Python,
the pinned npm tools (`npm ci`) and .NET 8, builds `tmdl-validate`, then runs ruff and pytest, and
writes the fidelity table into the job summary. Free: the repository is public. Action versions
were checked against their latest releases (checkout v7, setup-python v7, setup-node v7,
setup-dotnet v6) and their inputs against each version's `action.yml`. Not covered, by design:
anything needing Power BI Desktop.

**Verified locally**: with tools present and required, everything runs (101 passed; the one skip
is the live Azure test, which needs credentials CI doesn't have); with tools hidden, the tool tests
skip with the reason; hidden and required, they fail. The workflow itself first runs on the push.

---

## 2026-11-25 — Step 2: the written model is checked by Microsoft's TMDL parser

**Why.** `powerbi-report-author` validates only the report: in step 0 it still passed with the
whole `SemanticModel` folder deleted. `validate_model` checks the in-memory IR before writing, so
it can't see writer bugs — the multi-line measure bug found during 1a would have passed both.

**What.** `tools/tmdl-validate` is a small .NET 8 console app that loads a `definition/` folder
with TOM's `TmdlSerializer.DeserializeDatabaseFromFolder`, runs `Model.Validate()`, and prints one
JSON object (`format` / `metadata` / `validation` errors with file and line). `validate/tmdl_cli.py`
wraps it like `pbir_cli.py`; a new `validate_tmdl` node runs between `assemble` and
`validate_pbir`. The context flag became `run_output_validation` (one switch for both external
checks; `--no-validate` unchanged), and the PBIR stage name `preflight`, which wrongly suggested
it ran before the build, became `pbir`; the new one is `tmdl`.

**Design choices.**
- *A subprocess, not pythonnet*: the pipeline stays pure Python, .NET versions can't break the
  interpreter, and a missing tool is just an INFO "skipped" issue — the graph still completes
  without .NET.
- *.NET 8, not 9*: long-term support; the machine's .NET 9 SDK builds it.
- *The launcher exe is called directly*, never through the `dotnet` CLI, which is what hung in the
  step-0 spike. Building with `DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE=1` (and friends) made
  `dotnet publish` exit normally; `toolchain.dotnet_env()` sets them for every run.

**Verified.** All three samples load with no errors; a mis-indented property and a relationship to
a missing column are reported with file and line (`tests/test_tmdl_cli.py`, skipped when the tool
isn't built). The golden-master snapshot (validation off) is identical, so only the new and
renamed validator issues differ. Known blind spots, unchanged from the spike: DAX and M text, and
a measure named like a column.

---

## 2026-11-25 — Fidelity step 1a: structural expectations and a ratchet

**What.** `src/t2pbi/fidelity/` scores an emitted project against a hand-reviewed expectations
file per workbook (`samples/expected/<name>.toml`): for each Tableau sheet, the page, the
acceptable visual types and the fields per role a *faithful* Power BI report would have.
`scripts/fidelity.py` runs it; `tests/test_fidelity_structural.py` keeps it honest.

**Decisions.**
- *Expectations state the truth, not today's output.* What t2pbi fails today is listed per check
  under `known_gaps` with the reason. The test is a ratchet: an unexpected failure fails it, and so
  does a known gap that starts passing (delete it from the file), so the score can only be moved
  on purpose.
- *Judged on the files, not the IR.* The scorer reads `page.json` / `visual.json` and the TMDL
  measures, so writer bugs count against fidelity.
- *Role names are checked against the visual catalog* when the file is loaded: an expectation
  can't use a role that none of its allowed visual types has (the `SmallMultiples` trap again).
- *TOML, not YAML*: Python reads it with the standard library, so no new dependency.
- *Book1 only.* `superstore.twb`'s only worksheet has empty shelves and `sales_sql.twb` has none,
  so neither has anything to be faithful to; they stay model-mapping fixtures.
- *Reference screenshots come from the user*, once per workbook (`samples/reference/Book1/`,
  later a CLI option), with the embedded thumbnails as fallback (dropped 2026-11-27). The user's screenshots included
  Tableau's shelf panes and confirmed every expectation drafted from the XML; they also showed
  things I hadn't looked for in the XML: custom titles with dynamic filter inserts, number
  formats, an ascending sort and value labels. The point for the app: a reference picture
  surfaces gaps nobody thought to write a rule for. Names are matched loosely (case, spaces and
  punctuation ignored), because people won't type `Tooltip_ Profit Ratio by City.png`.

**Baseline.** Book1 scores **45/62 (73%)**; all 17 failures are known gaps, each a verified
BACKLOG item: date parts ignored, dimension calcs lost from colour, tooltip encodings not
migrated, viz-in-tooltip sheets as normal pages, count-of-table fields dropped, area charts not
stacked, map colour measure used as bubble size, custom titles not migrated. The dashboard scores
7/7.

**Found on the way: a latent TMDL writer bug.** A multi-line measure is written with its body at
the same indentation as its properties, so TOM reads the next property (e.g. `formatString`) as
part of the DAX — silently: the file still loads. Single-line measures and today's output (no
format strings) are unaffected. Fixed separately; see the format-constraints table.

---

## 2026-11-25 — Step 0: pinned toolchain, and what the Power BI tools can really do

**Decisions taken while planning the roadmap.** LLM: Azure OpenAI through the existing client
(a tool-calling, vision-capable deployment, configured by the operator). Corpus: Book1 only for
now. CI: GitHub Actions. The refinement agent edits **PBIR/TMDL files directly**; after refinement
the files, not the IR, are the source of truth.

**Toolchain pinned.** `tools/package.json` pins `powerbi-report-authoring-cli` 0.5.0 (was 0.1.4 on
PATH), `powerbi-desktop-bridge-cli` 1.1.0 and `powerbi-modeling-mcp` 1.0.1; `npm ci` in `tools/`.
`t2pbi/toolchain.py` prefers the pinned copy over PATH. Under 0.5.0 all three samples still
validate with 0 errors and 0 warnings; the refreshed visual catalog changed a few roles
(`cardVisual` gained `TrendVisualCategory`, slicers lost their one-field cap,
`hundredPercentStackedBarChart` no longer requires `Category`) and migration output was
byte-identical before and after (`scripts/snapshot_outputs.py`, now in the repo).

**Spikes, run against Book1 in Power BI Desktop 2.160 (Store):**
- *Rendering works unattended, once the machine is set up.* Two one-time prerequisites: the Store
  app isn't found by the Bridge CLI, so `PBI_DESKTOP_PATH` must point at `PBIDesktop.exe` inside
  the Store package folder (the `WindowsApps` alias is a reparse point the CLI rejects), and
  Desktop must have been signed in once — until then a sign-in dialog blocks the bridge with
  "Host is not ready to accept operations". Short (8.3) paths such as `ANDREA~1.GIO` also failed
  to open; use long paths.
- *Data loads without a click.* A freshly migrated PBIP opens with an empty model ("Some of the
  tables have incomplete or no data"). The Authoring MCP server's `model_operations
  RefreshWithXMLA` (read-write mode) against Desktop's local engine refreshes it: 10,194 Orders
  rows, Sales by Category matching. The data survives a Bridge reload from disk, so editing report
  files and re-screenshotting is cheap. (Microsoft's external-tools page says processing commands
  aren't supported in Desktop; through this server it worked.)
- *DAX can be validated by the real engine, with or without data.* `dax_query_operations
  Validate` caught both a syntax error and an unknown column — far stronger than our bracket
  check in `validate/dax.py`.
- *The MCP server edits a PBIP folder offline*: `ConnectFolder` → `measure_operations Update` →
  `database_operations ExportToTmdlFolder`, and the result loads in TOM. But it re-serializes
  every file in Microsoft's style (CRLF, measures before columns, unquoted `sourceColumn`, deeper
  M indentation), so the first agent edit would diff the whole model. Normalize the baseline
  through the same serializer before the first commit, or make our writer emit that style.
- *Python drives it from LangGraph*: `langchain-mcp-adapters` loads the 21 tools as LangChain
  tools; calls must share one session, because the server keeps its connection per session.
- *EULA.* The server refuses every call until its EULA is accepted, and its own tool description
  forbids an agent from accepting it unprompted. The user accepted it per process for these
  spikes; t2pbi will only start the server when the operator sets
  `PBI_MODELING_MCP_ACCEPT_EULA=true`, never on its own.
- *Embedded Tableau thumbnails are good enough to judge.* Book1's 192px images clearly show what
  our output loses — see the new known gaps in BACKLOG (monthly vs daily dates, the missing
  colour split). *(Reversed 2026-11-27: the judge now uses only the user's screenshots.)*

---

## 2026-11-25 — Direction: deterministic first pass, then an agentic refinement stage

**Context.** The pipeline is a deterministic Tableau → Power BI schema translation with LLM help
at two points (DAX translation, unmatched visuals). Every check we have measures *validity* —
does the project open, are the files well-formed — and nothing measures *fidelity*: does the
Power BI report show and mean what the Tableau one did. The long tail of Tableau features
(table calcs, sets, dual axes, actions, formatting) is where migrations fail, and more
deterministic rules alone won't cover it.

**Options considered.**
- *A — keep the deterministic pass and add an agentic refinement stage* that takes the baseline
  `.pbip`, the IR and the migration report, edits the project files with tools, and checks its
  work against validators, the Power BI engine and the original Tableau visuals.
- *B — rebuild as a fully agentic system* where each node is an agent that builds its component,
  reads documentation, validates and repairs itself, keeping a memory of learnings.

**Decision: A.** Parsing workbook XML and writing TMDL/PBIR have exact answers; an LLM does that
worse, slower and at higher cost than code, and would rediscover the format constraints in the
reference table below on every run. A migration product also has to be reproducible (same
workbook → same output) to be regression-tested, audited and costed. The agent's effort goes
where the input is genuinely ambiguous and where fidelity has to be judged.

**Shape of the agentic stage** (not built yet):
- A *subgraph* inside the existing LangGraph graph, after the deterministic pass — not a second
  system, so the graph stays the only runner.
- Validators become the agent's *tools*: every edit is followed by validation.
- It can only improve on the baseline: a change is kept only if it validates and fidelity
  doesn't drop, with each change committed to git so it can be rolled back. Same principle as
  `LLMVisualRouter` ("can only improve on the guess").
- Its work list is bounded: report issues plus fidelity gaps, under a budget, with a person
  approving semantic choices.
- This supersedes the idea of a graph-level `repair_ir` loop after the post-build validators;
  repair after writing becomes the agent's job.

**Tooling, checked against Microsoft Learn on 2026-11-25:**
- *Power BI Authoring MCP server* (local version generally available): edits semantic models in
  PBIP/TMDL folders on disk or in Desktop, and runs DAX queries — real DAX validation against the
  engine. It cannot edit report pages.
- *Power BI Desktop Bridge* and its `powerbi-desktop` CLI: open a PBIP in a running Desktop,
  reload after on-disk edits, capture each page as a PNG. Windows only, local named pipe, one
  operation at a time per Desktop window.
- *`powerbi-report-author`*: PBIR validation (already used). It ignores the semantic model
  entirely — tested by deleting the whole `SemanticModel` folder, which still validated.
- *TOM `TmdlSerializer`* (NuGet `Microsoft.AnalysisServices`): a throwaway spike loaded all three
  samples cleanly and caught 9 of 13 deliberate defects (indentation, unknown keywords, invalid
  enum and data-type values, unquoted names, duplicate columns, relationships to missing
  columns or tables, a deleted table file). It does not check DAX or M text, or a measure named like a column. Gotcha: the
  `dotnet` CLI hung on a background workload-update check after each build until
  `DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE=1` was set.
- *Report export to PDF/PNG via REST* needs Fabric/Premium capacity; Desktop Bridge screenshots
  cover local use.
- Tableau workbooks can embed sheet thumbnails: `Book1.twb` has 6, up to 192px — enough for a
  coarse chart-type and layout check.

**Constraints to design for.** Rendering needs the data (Desktop must refresh the model, so it
needs source access and credentials). Screenshot comparison is a weak signal; comparing numbers
(DAX query versus Tableau data) is stronger. Screenshots and query results carry customer data
to the model, so the LLM endpoint's data boundary is a decision, not a default.

**Deferred.** Turning recurring agent fixes into reusable rules — at run time (retrieved
examples, declarative rules) or as code via CI/CD — was discussed and left for later as too
complex for now.

---

## 2026-11-25 — Dead-code sweep after the graph refactor

A review of `main` (vulture plus reading every module) for code nothing reaches and logic written
twice. What was removed or merged, and why some of it is not obvious:

- **The DAX check in `validate_model` is gone.** It re-ran the bracket check over every measure
  as a "safety net", but since the graph refactor it could never fire: `validate_expressions`
  only lets a candidate into the model after the identical check, and everything else stays
  `BLANK()`. The expression loop is now the one place DAX is judged. If a future node writes DAX
  by another route, it must go through `check_dax` too, not rely on a later sweep.
- **IR fields that nothing filled or read were removed:** `PBIModel.expressions` /
  `PBIExpression` (never populated, and the TMDL writer never emitted it, so it implied support
  that didn't exist), `TableauDatasource.is_parameters`, `TableauRelation.type`,
  `MappingResult.report`. Re-add `expressions` together with an emitter when parameters are
  migrated.
- **`langgraph>=0.2` was a false floor.** The graph uses `context_schema` and `Runtime`, which
  arrived in LangGraph 0.6; an older install would have satisfied `pyproject.toml` and then
  failed at import. `langchain-core` is now declared, since the code imports it directly.
- **ImportError fallbacks in `llm/client.py` were removed.** `langchain-openai` and
  `azure-identity` are required dependencies, so "not installed" could not happen. The imports
  stay inside `build_chat_model` so the `--no-llm` path never loads them.
- **Merged duplicates:** one `strip_brackets` (was four copies), one `new_object_name` for
  page/visual ids, one `SCHEMA_BASE`, one `run_report_author` used by both the validation gate and
  `scripts/refresh_visual_catalog.py`, and severity as `IssueSeverity` end to end instead of
  strings mapped in each node. Tests share fixtures and a single `FakeChat` in `conftest.py`.

**Kept deliberately:** `MigrationReport.has_errors` and the visual-mapping `confidence` /
`rationale` look dead but are the hooks for two open decisions (see BACKLOG, *Decisions needed*).

**Verified** the same way as the refactor: every sample migrated with no LLM, with a fake LLM that
forces the repair loop, and with one whose visual-router answers are garbage. All emitted files
and report issues were snapshotted before and after, and were identical across all nine runs. The
shared CLI helper was checked against the real `powerbi-report-author` (its `catalog describe`
output matches the committed catalog). None of the samples reaches the LLM visual router, so its
fallback rests on the unit tests in `tests/test_visual_router_llm.py`.

---

## 2026-11-24 — The LangGraph graph is the only runner

**Context.** LangGraph was chosen at the start because this is an agentic accelerator:
validation stages, repair loops, LLM calls for the hard cases, and later human review. In
practice the CLI ran a plain `for stage in STAGES` loop; `build_graph()` wired the same stages
into a straight-line graph that nothing called or tested. The things LangGraph exists for had
been built *inside* nodes instead: the DAX retry loop lived in `_translate_and_repair`, the
"is there an LLM?" and "run the validator?" decisions were `if`s at the top of node functions.

**Decision.** One compiled `StateGraph` runs every migration (`graph/pipeline.py`), and the
hidden control flow became graph structure:

- *LLM or not* → router after `map_model`: `translate` / `no_llm` / `nothing_to_translate`.
- *DAX repair* → `translate_expressions` ⇄ `validate_expressions` loop on the `repair` route.
  Translation and checking are now pure helpers in `mapping/expression_translator.py`; the loop,
  the feedback and the attempt budget (`max_translation_attempts`) belong to the graph.
- *External PBIR validation* → router after `assemble`: `validate` / `skip`.

**State vs context.** `MigrationState` (Pydantic) holds data only; nodes return partial updates
and never mutate it. Issues use an append reducer (`Annotated[list, operator.add]`). The chat
model and run settings live in `MigrationContext`, injected via `runtime.context`, so the state
stays serializable. That is the precondition for checkpointing and human-in-the-loop interrupts,
neither of which is wired yet.

**Verified behaviour-preserving.** Before the change, every sample was migrated twice (no LLM,
and a fake LLM that answers each formula with unbalanced DAX first, forcing the repair path) and
every emitted file and report issue was snapshotted, with random ids masked and issues compared
as a sorted multiset. After the change the snapshot was identical on all six runs. One trap in
building that harness: Python's `hash()` of a string is randomized per process, so the fake LLM's
answers differed between two baseline runs until it used `zlib.crc32`.

**Not done here, deliberately.** Whether `validate_model` errors should block `assemble` (today
they are reported only, and the CLI exits 0) is a behaviour change, not a refactor; it is now a
one-edge change when decided.

---

## 2026-09-01 — Trellis vs legend is deterministic, so don't ask the LLM

The LLM router was being handed a choice it had no business making: whether a dimension becomes
small multiples (`Rows`) or an overlaid legend series (`Series`). It flipped small multiples to
legend often enough to matter.

The insight: **the shelf structure already answers this.** A dimension sharing the measure's row
shelf is a trellis; a dimension on the colour encoding is a legend. Both are read
deterministically from the workbook, so the decision was moved out of the ambiguous path
entirely and the mapping now reports full confidence.

General principle this established: the LLM resolves cases where the *workbook itself* is
ambiguous, never cases where we simply hadn't looked hard enough at the input.

---

## 2026-08-31 — Guardrails: catalog, router fallback, and a real validation gate

Three defences added the same week, all aimed at the same failure mode — emitting a `.pbip` that
opens but renders blank.

**Visual catalog as a hard guardrail.** `src/t2pbi/mapping/data/visual_catalog.json` is
generated from `powerbi-report-author catalog describe`, Microsoft's authoritative capability
metadata, via `scripts/refresh_visual_catalog.py`. Every mapping is checked against it before
emission, so an unknown role, an over-filled role, or a measure placed in a `Grouping` role is
caught here rather than becoming a silently blank visual. Regenerate when targeting a newer
PBIR/Desktop version — do not hand-edit the JSON.

This is why role names must come from the catalog and not from intuition: the small-multiples
role is `Rows`, *not* `SmallMultiples`. That cost a debugging cycle.

**Router can only ever improve on the guess.** `LLMVisualRouter` reconstructs its answer from
the catalog and re-validates it; an unknown visual type, an empty assignment, or one missing a
required role is rejected in favour of the deterministic guess. Provider errors, unparseable
JSON and worse-than-baseline answers all fall back. It cannot produce an invalid visual.

**PBIR validation as a post-build gate.** `powerbi-report-author validate` runs after assembly
and its diagnostics fold into the migration report. Environment-only failures (e.g. schema
unreachable offline) are downgraded to INFO so a disconnected run never fails spuriously.

---

## 2026-08-28 — Shelf semantics drive orientation, not mark type alone

Mapping mark type → visual type isn't enough. Tableau's convention is `cols` = X axis, `rows` =
Y axis, and a measure on `cols` means the author wanted **horizontal** bars. Without reading
that, a horizontal bar chart came out as a transposed column chart and time axes went missing
on sheets like *Sales by Category/Segment*.

The rule now: measure on cols alone → horizontal; otherwise vertical, with the axis dimension
taken from the opposite shelf.

---

## 2026-08-27 — Strict column typing, and why errors are surfaced not swallowed

CSV and Excel sources load every column as text after `PromoteHeaders`, so model columns
rendered as text despite carrying the correct TMDL `dataType`. Partitions now append a
`Table.TransformColumnTypes` step derived from the model's own column types.

**Deliberately strict.** Bad values are *not* coerced to null — that matches native Power BI
import behaviour and keeps data-quality problems discoverable. Each file-sourced table gets an
INFO note pointing at the `Errors in <table>` query, so a postal code typed as a number surfaces
instead of vanishing.

Ordering constraint: partitions are built **after** hidden join-key columns are added, so those
get typed too.

---

## 2026-08-27 — Initial architecture: staged pipeline over a central IR

A LangGraph pipeline over a central IR, with deterministic code doing parsing and generation and
LLMs used surgically for the hard reasoning only (calc → DAX/M translation, ambiguous visual
mapping, repair). The pipeline degrades to a fully deterministic path with no LLM configured,
producing an openable model with untranslated measures flagged in the report.

---

## Reference: format constraints Power BI Desktop enforces

Each of these was found by a rendering or load failure, not by documentation. Changing any of
them is almost certainly a regression — the tests in `tests/test_pipeline.py` guard several.

| Constraint | Consequence if wrong |
| --- | --- |
| `.pbip` `$schema` must match Desktop's exact pattern | Desktop refuses the project |
| PBIR `version.json` must be `2.0.0` (not `1.0.0`) | Report does not render |
| `.platform` files required for Report *and* SemanticModel | Validator errors |
| Base theme resource must be emitted, not just referenced | Rendering fails |
| `defaultPowerBIDataSourceVersion: powerBI_V3` in `model.tmdl` | Desktop refuses modeling changes |
| Files written without a BOM | Load failure |
| Visual container format `2.12.0` | Visual does not render |
| Role names come from the visual catalog (`Rows`, not `SmallMultiples`) | Blank visual, no error |
| Multi-line TMDL expressions indented one level deeper than the object's properties | The next property (e.g. `formatString`) is read as part of the DAX; the file still loads |
| A measure name is unique in the whole model, and no measure is named like a column of its table | Desktop "Issues were found", nothing opens; TOM's deserializer accepts both |
| No circular dependency, counting context transition (a calculated column with CALCULATE or a measure reference depends on every column of its table) | Desktop "Issues were found", nothing opens; both validators accept it (DEVLOG 2026-12-03) |
| A TMDL table file name is Windows-safe (no `\|`, `:`, …) and unique ignoring case | The migration crashes writing the file |
| A chart with several measures on Y (or Y2) takes no Legend / Series field | "There's too many columns in the Legend bucket" on the visual |
| A text calculated column whose SWITCH over a measure or constant can return `BLANK()` is wrapped in `CONVERT(…, STRING)` | Typed Variant: "Columns do not support the Variant data type", the column holds no data, its visuals fail |
| Every Category projection is `active` (except a map's location drill path) | Only the active level is drawn; nested levels are summed into the top one |
| `ORDERBY` takes (column, order) pairs: `ORDERBY(a, ASC, b, ASC)` | "Unexpected value for ORDER argument", the visual fails |
| A window function along a column that has a `sortByColumn` holds the sort column in its relation | Each mark keeps its sort-number filter: every other mark computes blank |
| A property value that is a field is wrapped: `{"expr": {"Measure": …}}` | The bare `{"Measure": …}` passes the PBIR validator and Desktop silently draws nothing |
| A card's `referenceLabel` selector is `{"data": [{"dataViewWildcard": {"matchingOption": 0}}], "metadata": <callout queryRef>, "id": "1"}` | Metadata alone, or no selector: no reference label, no error |
| A CSV boolean is read from its text (Hyper's `COPY … CSV` writes `t`/`f`) | `type logical` can't read `t`/`f`: the column loads blank and its filters remove every row |
