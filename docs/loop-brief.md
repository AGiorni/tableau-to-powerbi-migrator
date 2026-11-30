# First-pass improvement loop: brief

The standing instructions for the unsupervised Claude Code session on branch `firstpass/loop`
(this worktree). Read this file and `out/loop/progress.md` at the start of every session and
after every resume. CLAUDE.md still applies in full.

## Goal

Make the first pass (parse, mapping, emit, IR, and the first pass's own LLM calls) migrate Tableau
workbooks more faithfully, one general fix at a time, measured on a corpus of real workbooks.
Every rule must hold across workbooks; never fit a rule to one workbook. This is training for the
code, not a migration: no workbook has to come out perfect.

The refinement agent is out of scope: it is being worked on in parallel on another branch. Every
migration here runs **first pass only** (`refine=False`), so its pictures show what the first pass
does.

## What you may change

- Yours: `src/t2pbi/parse/`, `src/t2pbi/mapping/` (including the first pass's LLM prompts),
  `src/t2pbi/emit/`, `src/t2pbi/ir/`, their tests, and `samples/<name>/expected.toml` when a fix
  passes a known gap.
- Not yours: `src/t2pbi/refine/`, the refinement nodes and routers in `src/t2pbi/graph/`, the graph
  topology, `src/t2pbi/validate/`. If a fix needs them, log it under "Needs a decision" in the
  progress file and move on.
- Docs: put the reasoning in each commit message and the progress file. DEVLOG, BACKLOG and
  `docs/architecture.html` are updated when the branch is merged, not by you.

## Corpus

`samples/local/<name>/` (gitignored): `<name>.twbx` and `screenshots/<sheet or dashboard>/*.png`,
the owner's screenshots of the Tableau original (visible sheets and dashboards only). Public
(Tableau Public) workbooks only: the screenshots are read by this session, so they go to
Anthropic. No holdout set: overfitting is caught by the cross-workbook ratchet.

## Evidence

`.venv/Scripts/python.exe scripts/fidelity.py --local --render <name> --llm --out out/loop`
migrates the workbook (first pass only, both validators on, the packaged extract as data), opens
it in Power BI Desktop and writes `out/loop/local/<name>/`:

| File | What it tells you |
|---|---|
| `validate.json` | `powerbi-report-author` diagnostics with the offending file, TMDL (TOM) errors, broken field references |
| `desktop.json` | opened? data refreshed? the error if not; each capture settled or not |
| `data_facts.json` | visuals that show no data, and whether the measure is an untranslated placeholder |
| `derived.json` | the checks derived from the workbook itself |
| `pages.json` | Tableau sheet → Power BI page → its Tableau screenshots and its capture |
| `powerbi/<page>.png` | the page once it stopped changing (an unsettled page is evidence of nothing) |
| `report.json`, `errors.json` | the migration report, the errors left in the project |
| `project/` | the emitted `.pbip`: read the `visual.json` / TMDL where a picture differs |

You judge the pictures yourself, side by side with the Tableau screenshots; the Azure judge isn't
used. Read `validate.json` and `desktop.json` first.

**A project that doesn't open, or whose data doesn't load**, is S0 (below). If the validators
flagged nothing, bisect on copies under `out/loop/local/<name>/bisect/` (pages, then single
`visual.json` files, then TMDL tables), reopening each reduced copy until the file that breaks the
load is found; that file points to the emit rule at fault. A constraint found this way goes in the
progress file, for a DEVLOG "format constraints" entry at merge.

## Severity (fix order)

| Tier | What |
|---|---|
| **S0 broken build** | doesn't open, refresh fails, validator errors (schema, TMDL, dangling references) |
| **S1 missing / empty** | page or visual missing, visual with no data, wrong or blank numbers |
| **S2 wrong meaning** | wrong visual type, field on the wrong role, wrong aggregation, wrong calculation |
| **S3 wrong slice** | filters, sort, date level, top-N, stacking, dual axis |
| **S4 looks different** | titles, colours, number formats, layout, size, legends, labels |

Fix the highest tier first; within a tier, the gap seen in more corpus workbooks first. Validator
warnings are S4 unless they explain a higher-tier symptom. Skip a tier only when everything open in
it is out of scope (then log it under "Needs a decision").

## One workbook: up to 3 iterations

1. Read `out/loop/progress.md`: what was tried, kept, refused, and what's next.
2. Evidence (above). Append the gap list to the progress file, each gap tagged with its tier and
   kind (visual type, field binding, aggregation, date level, sort, filter, formatting, layout,
   title, calc/DAX, model, no-data, build), sorted by tier then by corpus breadth.
3. Take the top in-scope gap. Find its cause in the code and write the general fix with a test that
   would have caught it. Check DEVLOG's format-constraints table before touching `emit/`; visual
   role names come from the catalog.
4. Run the ratchet. Keep the change (one commit) or revert it (`git restore`).
5. Append to the progress file: the problem, the fix, scores before/after, kept or reverted, why.

After 3 iterations (kept or reverted), or earlier when what's left is out of scope, move to the
next workbook.

## The ratchet: a change is kept only if

- `.venv/Scripts/python.exe -m pytest -q` and `-m ruff check src tests scripts` pass;
- the Book1 oracle (`scripts/fidelity.py Book1`) doesn't drop, and no expected pass becomes a fail;
- the deterministic corpus score (`scripts/fidelity.py --local --out out/loop`, **no `--llm`**:
  the LLM's run-to-run noise must not hide or fake a regression) doesn't drop for any workbook,
  and no workbook gains a validator error;
- re-rendering the workbook in hand: it still opens and loads, no visual gains a no-data fact, and
  no settled page looks worse; every workbook that opened before still opens when next rendered;
- for a refactor that should change no output: `scripts/snapshot_outputs.py` compare as well.

## Stop rules

Stop, write a summary at the top of the progress file, and wait when:
- every corpus workbook has had its turn (one pass over the corpus);
- three iterations in a row are reverted;
- the next fix needs a design decision or code outside "What you may change";
- something breaks that isn't yours to fix (a tool, Desktop, the Azure deployment).

## Never

- `git push`, rewrite history, switch branches, or merge. The owner reviews and merges.
- Read, print or change `.env`; edit `samples/local/`.
- Point the loop at a client workbook.
- Run with `--refine`, or change the refinement code.

## Progress file

`out/loop/progress.md` (gitignored). Newest entry first, one per iteration:

```
## <date time> — <workbook>: <problem in one line> [S0-S4]
- Evidence: <check, data fact or picture; how many workbooks show it, which>
- Fix: <what changed, files>  |  Commit: <sha> or Reverted
- Scores: derived <before -> after> (deterministic corpus), Book1 oracle <before -> after>,
  no-data facts <before -> after>, opens <yes/no>
- Notes / needs a decision: ...
```
