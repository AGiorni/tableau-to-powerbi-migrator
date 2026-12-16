import { useEffect, useMemo, useState } from "react";
import {
  captureUrl, get, moreRounds, openItem, post, type Deliverable, type MoreRounds, type HandoverView, type Problem, type RunView, type Severity, type Signal,
} from "./api";
import { clock, duration, money, since, tokens, when } from "./format";
import { useRun, useTick } from "./hooks";
import { go } from "./nav";
import { StatusPill } from "./RunsScreen";
import { SevBadge, SeverityLegend } from "./Severity";

const TABS: readonly (readonly [string, string])[] = [
  ["problems", "Problems"],
  ["pages", "Pages"],
  ["rounds", "Rounds"],
  ["activity", "Activity"],
];

export function RunScreen({ runKey, tab }: { runKey: string; tab?: string }) {
  const { view, error, live } = useRun(runKey);
  const [focus, setFocus] = useState<Focus | null>(null);

  if (error && !view) return <section className="page"><p className="error">{error}</p></section>;
  if (!view) return <section className="page"><p className="muted">Loading…</p></section>;
  const run = view.summary;
  // A finished run leads with its handover: what the developer picks the work up from.
  const handover = !!view.result?.deliverables.some((d) => d.kind === "handover");
  const tabs = handover ? [["handover", "Handover"] as const, ...TABS] : TABS;
  const current = tabs.some(([k]) => k === tab) ? tab! : handover ? "handover" : "problems";

  const showProblems = (signal: Signal) => {
    setFocus({ keys: signal.keys, label: signal.label, at: Date.now() });
    go("run", runKey, "problems");
  };

  return (
    <section className="page">
      <RunHeader view={view} live={live} />
      {view.result && <ResultPanel view={view} />}
      {view.pause && <PausePanel view={view} />}
      {run.status === "interrupted" && <InterruptedPanel view={view} />}
      {run.status === "failed" && (
        <div className="panel warn">
          <h2>The run couldn't start</h2>
          <p>{run.detail}</p>
          <details>
            <summary>Console output</summary>
            <pre>{view.console}</pre>
          </details>
        </div>
      )}
      <StageTrack view={view} />
      <div className="columns">
        <CostPanel view={view} />
        <div className="tabs-area">
          {view.signals.length > 0 && <Signals signals={view.signals} onProblems={showProblems} />}
          <nav className="tabs" role="tablist">
            {tabs.map(([key, label]) => (
              <a key={key} role="tab" aria-selected={current === key} className={current === key ? "on" : ""}
                 href={`#/run/${encodeURIComponent(runKey)}/${key}`}>
                {label}
                <span className="count">{count(view, key)}</span>
              </a>
            ))}
          </nav>
          {current === "handover" && <HandoverTab runKey={run.key} />}
          {current === "problems" && (
            <Problems problems={view.problems} focus={focus} onClear={() => setFocus(null)}
                      scale={view.severities} note={view.severity_note} />
          )}
          {current === "pages" && <Pages view={view} />}
          {current === "rounds" && <Rounds view={view} />}
          {current === "activity" && <ActivityFeed view={view} />}
        </div>
      </div>
    </section>
  );
}

function count(view: RunView, tab: string): string {
  if (tab === "problems") return String(view.problems.length);
  if (tab === "pages") return String(view.pages.length);
  if (tab === "rounds") return String(view.rounds.length);
  return "";
}

// ---------------------------------------------------------------------------- header and controls

function useAction(): [(f: () => Promise<unknown>) => void, string | null, boolean] {
  const [message, setMessage] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const run = (f: () => Promise<unknown>) => {
    setBusy(true);
    setMessage(null);
    f()
      .catch((e) => setMessage(String(e.message ?? e)))
      .finally(() => setBusy(false));
  };
  return [run, message, busy];
}

function RunHeader({ view, live }: { view: RunView; live: boolean }) {
  const run = view.summary;
  const [act, message, busy] = useAction();
  const [copied, setCopied] = useState<string | null>(null);
  const base = `/api/runs/${run.key}`;
  const openCopy = () =>
    act(() => post<{ copy: string }>(`${base}/open-copy`).then((r) => setCopied(r.copy)));
  const stop = () => {
    if (window.confirm("Stop the run now? The step in progress is lost (and what it spent); resuming redoes it from its start.")) {
      act(() => post(`${base}/stop`));
    }
  };
  return (
    <div className="run-header">
      <div>
        <a href="#/" className="back">← Runs</a>
        <h1>
          {run.name} <StatusPill run={run} />
        </h1>
        <p className="muted">
          Started {when(run.started)} · {run.detail}
          {run.status === "running" && (live ? " · live" : " · reconnecting…")}
        </p>
        <p className="where">
          <span className="muted">Folder</span> <code>{run.folder}</code>
          <button className="small" disabled={busy} onClick={() => act(() => openItem(run.key, "folder"))}
                  title="Opens File Explorer on the run's folder, the project selected.">
            Show in folder
          </button>
          <CopyButton text={run.folder} />
        </p>
      </div>
      <div className="actions">
        {run.status === "running" && !run.pause_requested && (
          <button disabled={busy} onClick={() => act(() => post(`${base}/pause`))}
                  title="The run pauses before its next round (a round in progress finishes) and keeps everything.">
            Pause at next stop point
          </button>
        )}
        {run.status === "running" && run.pause_requested && (
          <button disabled={busy} onClick={() => act(() => post(`${base}/cancel-pause`))}>Cancel pause</button>
        )}
        {run.status === "running" && (
          <button className="danger" disabled={busy} onClick={stop}>Stop now</button>
        )}
        {view.pbip && run.status !== "finished" && (
          <button disabled={busy} onClick={openCopy}
                  title="Opens a copy of the project as its latest round left it, never the folder the run works in.">
            Open the latest round in Desktop
          </button>
        )}
      </div>
      {message && <p className="error wide">{message}</p>}
      {copied && <p className="note wide">Opening a copy in Power BI Desktop: <code>{copied}</code></p>}
    </div>
  );
}

function CopyButton({ text, label = "Copy path" }: { text: string; label?: string }) {
  const [copied, setCopied] = useState(false);
  const copy = () => {
    if (!navigator.clipboard) {
      window.prompt("Copy it from here:", text);
      return;
    }
    navigator.clipboard.writeText(text).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    });
  };
  return <button className="small" onClick={copy}>{copied ? "Copied" : label}</button>;
}

function ResultPanel({ view }: { view: RunView }) {
  const result = view.result!;
  const run = view.summary;
  const [act, message, busy] = useAction();
  const [opened, setOpened] = useState<string | null>(null);
  const open = (what: "project" | "folder" | "handover" | "problems") =>
    act(() => openItem(run.key, what).then((r) => setOpened(r.path)));
  const buttons = (d: Deliverable) => {
    switch (d.kind) {
      case "project":
        return (
          <>
            <button className="primary" disabled={busy} onClick={() => open("project")}
                    title="Opens the project itself: the run has ended, so it is yours to carry on.">
              Open in Power BI Desktop
            </button>
            <button className="small" disabled={busy} onClick={() => open("folder")}>Show in folder</button>
            <CopyButton text={d.path} />
          </>
        );
      case "handover":
        return (
          <>
            <button className="small" onClick={() => go("run", run.key, "handover")}>Read it here</button>
            <button className="small" disabled={busy} onClick={() => open("handover")}>Open the file</button>
          </>
        );
      case "problems":
        return (
          <>
            <button className="small" onClick={() => go("run", run.key, "problems")}>See them here</button>
            <button className="small" disabled={busy} onClick={() => open("problems")}>Open the file</button>
          </>
        );
      case "history":
        return <button className="small" onClick={() => go("run", run.key, "rounds")}>See the rounds</button>;
      default:
        return <CopyButton text={d.path} />;
    }
  };
  return (
    <div className="panel done">
      <h2>{result.headline}</h2>
      {result.counts && <p>{result.counts}</p>}
      {result.start_here && <p className="muted">{result.start_here}</p>}
      {result.deliverables.length > 0 && (
        <ul className="deliverables">
          {result.deliverables.map((d) => (
            <li key={d.kind}>
              <div className="what">
                <strong>{d.title}</strong>
                <span className="muted small">{d.what}</span>
                <code>{d.path}</code>
              </div>
              <div className="actions">{buttons(d)}</div>
            </li>
          ))}
        </ul>
      )}
      {message && <p className="error">{message}</p>}
      {opened && <p className="note">Opening <code>{opened}</code></p>}
      {result.more && <MoreRoundsBox runKey={run.key} more={result.more} problems={view.problems} scale={view.severities} />}
    </div>
  );
}

// More rounds for a finished run: the open problems first, then the ones set aside (the owner's
// rule, 2026-12-15); or only the problems the user picks (the owner's decision, the same day).
// A run with a budget needs more of it; the default covers N rounds at what a round has cost so
// far, rounded up to the half.
function MoreRoundsBox({ runKey, more, problems, scale }: { runKey: string; more: MoreRounds; problems: Problem[]; scale: Severity[] }) {
  const [act, message, busy] = useAction();
  const [rounds, setRounds] = useState("2");
  const [budget, setBudget] = useState<string | null>(null); // null: follow the rounds
  const [choosing, setChoosing] = useState(false);
  const [picked, setPicked] = useState<Set<string>>(() => new Set());
  const byKey = useMemo(() => new Map(problems.map((p) => [p.key, p])), [problems]);
  const candidates = more.candidates.map((key) => byKey.get(key)).filter((p): p is Problem => p !== undefined);
  const chosen = candidates.filter((p) => picked.has(p.key)).map((p) => p.key);
  const toggle = (key: string) =>
    setPicked((before) => {
      const after = new Set(before);
      if (!after.delete(key)) after.add(key);
      return after;
    });
  const n = Math.floor(Number(rounds));
  const valid = n >= 1 && n <= 20;
  const suggested = more.per_round ? Math.ceil(more.per_round * (valid ? n : 1) * 2) / 2 : 1;
  const amount = budget ?? String(suggested);
  const add = more.budgeted ? Number(amount) : null;
  const ok = valid && (add === null || add > 0) && (!choosing || chosen.length > 0);
  return (
    <div className="more">
      <h3>More rounds</h3>
      <p>{choosing ? more.picked_plan : more.plan} {more.cost}</p>
      <label className="switch">
        <input type="checkbox" checked={choosing} onChange={(e) => setChoosing(e.target.checked)} /> Choose the problems
      </label>
      {choosing && (
        <div className="problem-pick">
          <div className="problem-pick-actions">
            <button className="small" onClick={() => setPicked(new Set(candidates.filter((p) => p.status === "open").map((p) => p.key)))}>
              Tick all open
            </button>
            <button className="small" onClick={() => setPicked(new Set())}>Clear</button>
            <span className="muted small">{chosen.length} of {candidates.length} picked</span>
          </div>
          <ul className="pick-list">
            {candidates.map((p) => (
              <li key={p.key} className={p.status.replace(" ", "-")}>
                <label>
                  <input type="checkbox" checked={picked.has(p.key)} onChange={() => toggle(p.key)} />
                  <SevBadge name={p.severity} scale={scale} />
                  <span className="what">
                    <strong>{[p.page, p.element].filter(Boolean).join(" · ") || p.key}</strong>
                    <span>{p.description}</span>
                  </span>
                  <span className="tag">{p.status}</span>
                </label>
              </li>
            ))}
          </ul>
        </div>
      )}
      <div className="pause-actions">
        <label>
          Rounds
          <input type="number" min="1" max="20" step="1" value={rounds} onChange={(e) => setRounds(e.target.value)} />
        </label>
        {more.budgeted && (
          <label>
            Add budget ({more.currency})
            <input type="number" min="0" step="0.5" value={amount} onChange={(e) => setBudget(e.target.value)} />
          </label>
        )}
        <button className="primary" disabled={busy || !ok}
                onClick={() => act(() => moreRounds(runKey, n, add, choosing ? chosen : []))}>
          Run {valid ? n : "…"} more round{n === 1 ? "" : "s"}
          {choosing && ` on ${chosen.length} problem${chosen.length === 1 ? "" : "s"}`}
        </button>
      </div>
      <p className="muted small">
        Close the project in Power BI Desktop first, saving what you want to keep: the rounds open their own Desktop and
        change the project's files. Edits you made since the run ended are kept, as a commit of their own.
      </p>
      {message && <p className="error">{message}</p>}
    </div>
  );
}

function PausePanel({ view }: { view: RunView }) {
  const pause = view.pause!;
  const run = view.summary;
  const [act, message, busy] = useAction();
  const [amount, setAmount] = useState("2");
  const resume = (body: object) => act(() => post(`/api/runs/${run.key}/resume`, body));
  return (
    <div className="panel pause">
      <div>
        <h2>{pause.reason_text}</h2>
        <p>{pause.detail && `${pause.detail} `}Everything done so far is saved.</p>
        <p className="muted">
          Continue: {pause.next}. Finish now: {pause.finish}.
        </p>
      </div>
      {run.can_resume ? (
        <div className="pause-actions">
          <label>
            Add budget ({run.currency})
            <input type="number" min="0" step="0.5" value={amount} onChange={(e) => setAmount(e.target.value)} />
          </label>
          <button className="primary" disabled={busy || !(Number(amount) > 0)}
                  onClick={() => resume({ add_budget: Number(amount) })}>
            Add {money(Number(amount) || 0, run.currency)} and continue
          </button>
          {pause.reason !== "budget" && (
            <button disabled={busy} onClick={() => resume({})}>Continue</button>
          )}
          <button disabled={busy} onClick={() => resume({ finish: true })}>Finish now</button>
        </div>
      ) : (
        <p className="muted">{run.resume_hint}</p>
      )}
      {message && <p className="error">{message}</p>}
    </div>
  );
}

function InterruptedPanel({ view }: { view: RunView }) {
  const run = view.summary;
  const [act, message, busy] = useAction();
  return (
    <div className="panel warn">
      <div>
        <h2>Cut off</h2>
        <p>{run.detail} The work up to the last finished step is saved; the files go back to it on resume.</p>
      </div>
      {run.can_resume ? (
        <div className="pause-actions">
          <button className="primary" disabled={busy} onClick={() => act(() => post(`/api/runs/${run.key}/resume`, {}))}>
            Resume
          </button>
        </div>
      ) : (
        <p className="muted">{run.resume_hint}</p>
      )}
      {message && <p className="error">{message}</p>}
    </div>
  );
}

// ---------------------------------------------------------------------------- stages and cost

function StageTrack({ view }: { view: RunView }) {
  useTick(view.now ? 1000 : 60_000);
  return (
    <div className="track-area">
      <ol className="track">
        {view.stages.map((stage) => (
          <li key={stage.key} className={stage.state} title={stage.seconds ? duration(stage.seconds) : undefined}>
            {stage.label}
          </li>
        ))}
      </ol>
      {view.now && (
        <p className="now">
          <span className="dot" /> {view.now.text}
          {view.now.since && <span className="muted"> · for {since(view.now.since)}</span>}
          {view.now.max_calls > 0 && (
            <span className="calls">
              <span className="bar"><i style={{ width: `${Math.min(100, (100 * view.now.calls) / view.now.max_calls)}%` }} /></span>
              {view.now.calls} of {view.now.max_calls} agent calls this round
            </span>
          )}
        </p>
      )}
    </div>
  );
}

function CostPanel({ view }: { view: RunView }) {
  const spend = view.spending;
  if (!spend) {
    return (
      <aside className="cost">
        <h2>Cost</h2>
        <p className="muted">No spending recorded: the model's prices aren't set (T2PBI_PRICE_* in .env).</p>
        <Times view={view} />
      </aside>
    );
  }
  const budget = spend.budget;
  const max = Math.max(spend.spent, budget ?? 0) || 1;
  const within = budget !== null ? Math.min(spend.spent, budget) : spend.spent;
  const over = budget !== null ? Math.max(0, spend.spent - budget) : 0;
  const top = Math.max(...spend.rows.map((r) => r.cost), 0.0001);
  return (
    <aside className="cost">
      <h2>Cost</h2>
      <p className="big">
        {money(spend.spent, spend.currency)}
        <small>{budget !== null ? ` of ${money(budget, spend.currency)} budget` : " · no budget"}</small>
      </p>
      <div className="meter" aria-label="Spent against budget">
        <i style={{ width: `${(100 * within) / max}%` }} />
        {over > 0 && <b style={{ width: `${(100 * over) / max}%` }} />}
      </div>
      {over > 0 && (
        <p className="muted small">The orange part is the overshoot: a round that has started always finishes before the run pauses.</p>
      )}
      <p className="muted small">
        {spend.calls} model calls · {tokens(spend.tokens)}
        {spend.tokens > 0 && ` · ${Math.round((100 * spend.cached) / Math.max(1, spend.tokens))}% read from cache`}
      </p>
      <div className="rows">
        {spend.rows.map((row) => (
          <div className="row" key={row.step} title={`${row.step}: ${row.calls} calls, ${tokens(row.tokens)}`}>
            <span>{row.label}</span>
            <span className="hbar"><i style={{ width: `${Math.max(1, (100 * row.cost) / top)}%` }} /></span>
            <span className="num">{money(row.cost, spend.currency)}</span>
          </div>
        ))}
      </div>
      <Times view={view} />
    </aside>
  );
}

function Times({ view }: { view: RunView }) {
  if (!view.times.length) return null;
  return (
    <>
      <h3>Time</h3>
      <div className="rows">
        {view.times.map((t) => (
          <div className="row two" key={t.label}>
            <span>{t.label}</span>
            <span className="num">{duration(t.seconds)}</span>
          </div>
        ))}
      </div>
    </>
  );
}

function Signals({ signals, onProblems }: { signals: Signal[]; onProblems: (signal: Signal) => void }) {
  return (
    <div className="signals" aria-label="Where the agents struggle">
      {signals.map((s, i) => (
        <button key={i} className={`signal ${s.kind}`} title={s.detail}
                onClick={() => (s.keys.length ? onProblems(s) : undefined)}>
          <strong>{s.title}</strong> <span>{s.detail}</span>
        </button>
      ))}
    </div>
  );
}

// ---------------------------------------------------------------------------- tabs

function HandoverTab({ runKey }: { runKey: string }) {
  const [page, setPage] = useState<HandoverView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [act, message, busy] = useAction();
  useEffect(() => {
    get<HandoverView>(`/api/runs/${runKey}/handover`).then(setPage, (e) => setError(String(e.message ?? e)));
  }, [runKey]);
  if (error) return <p className="muted">{error}</p>;
  if (!page) return <p className="muted">Loading…</p>;
  return (
    <div>
      <p className="where">
        <code>{page.path}</code>
        <button className="small" disabled={busy} onClick={() => act(() => openItem(runKey, "handover"))}>Open the file</button>
        <CopyButton text={page.path} />
      </p>
      {message && <p className="error">{message}</p>}
      {/* The server renders it with raw HTML off (runs.render_markdown): no markup of the workbook's or the LLM's. */}
      <article className="markdown" dangerouslySetInnerHTML={{ __html: page.html }} />
    </div>
  );
}

// The problems a signal is about, picked by a click on it: when, so a second click shows them again.
type Focus = { keys: string[]; label: string; at: number };

const PICKED = "picked"; // the status filter that lists a signal's problems

function inRounds(rounds: number[]) {
  return `round${rounds.length > 1 ? "s" : ""} ${rounds.join(", ")}`;
}

function Problems({ problems, focus, onClear, scale, note }: {
  problems: Problem[]; focus: Focus | null; onClear: () => void; scale: Severity[]; note: string;
}) {
  const [status, setStatus] = useState<string>("open");
  const [page, setPage] = useState<string>("");
  const [open, setOpen] = useState<string | null>(null);
  // A click on a signal lists just its problems, under a chip of their own; the list's own filters
  // (or the chip's ×) go back to the usual lists.
  useEffect(() => {
    if (!focus) return;
    setStatus(PICKED);
    setPage("");
    setOpen(focus.keys.length === 1 ? focus.keys[0] : null);
    window.requestAnimationFrame(() =>
      document.getElementById("problem-list")?.scrollIntoView({ block: "start" }));
  }, [focus]); // only a new pick moves the list, not the problems updating
  const choose = (s: string) => {
    setStatus(s);
    onClear();
  };
  const picked = status === PICKED && focus ? focus : null;
  const pages = useMemo(() => [...new Set(problems.map((p) => p.page).filter(Boolean))].sort(), [problems]);
  const shown = problems.filter((p) =>
    (picked ? picked.keys.includes(p.key) : status === "all" || p.status === status) && (!page || p.page === page));
  return (
    <div id="problem-list">
      <div className="filters">
        {picked && (
          <button className="chip on" onClick={() => choose("open")} title="Show the open problems again">
            {picked.label} ({problems.filter((p) => picked.keys.includes(p.key)).length}) <span aria-label="clear">×</span>
          </button>
        )}
        {["open", "resolved", "set aside", "all"].map((s) => (
          <button key={s} className={`chip ${status === s ? "on" : ""}`} onClick={() => choose(s)}>
            {s === "all" ? "All" : s[0].toUpperCase() + s.slice(1)} ({s === "all" ? problems.length : problems.filter((p) => p.status === s).length})
          </button>
        ))}
        <select value={page} onChange={(e) => setPage(e.target.value)} aria-label="Page">
          <option value="">All pages</option>
          {pages.map((p) => <option key={p}>{p}</option>)}
        </select>
      </div>
      <SeverityLegend scale={scale} note={note} />
      {shown.length === 0 && <p className="muted">Nothing here.</p>}
      <ul className="problems">
        {shown.map((p) => (
          <li key={p.key} id={`problem-${p.key}`}
              className={`${p.status.replace(" ", "-")} ${picked?.keys.length === 1 && picked.keys[0] === p.key ? "focus" : ""}`}>
            <button className="problem-row" onClick={() => setOpen(open === p.key ? null : p.key)} aria-expanded={open === p.key}>
              <SevBadge name={p.severity} scale={scale} />
              <span className="what">
                <strong>{[p.page, p.element].filter(Boolean).join(" · ") || p.key}</strong>
                <span>{p.description}</span>
                {p.came_back_in_rounds.length > 0 && <span className="came-back">Came back in {inRounds(p.came_back_in_rounds)}</span>}
              </span>
              <span className="tag">{p.status === "resolved" ? `resolved in round ${p.resolved_in_round}` : `${p.attempts} ${p.attempts === 1 ? "try" : "tries"}`}</span>
            </button>
            {open === p.key && (
              <div className="problem-detail">
                {p.agent_said.length > 0 && (
                  <>
                    <h4>What the agent said</h4>
                    <ul>{p.agent_said.map((s, i) => <li key={i}>{s}</li>)}</ul>
                  </>
                )}
                {p.how_addressed && <p><strong>How it was addressed:</strong> {p.how_addressed}</p>}
                {p.why_not_resolved && <p><strong>Why it isn't resolved:</strong> {p.why_not_resolved}</p>}
                <p className="muted small">
                  Found {p.found_in_round ? `after round ${p.found_in_round}` : "at the start"} by {p.source}
                  {p.came_back_in_rounds.length > 0 && ` · came back in ${inRounds(p.came_back_in_rounds)}`}
                  {p.targeted_in_rounds.length > 0 && ` · targeted in ${inRounds(p.targeted_in_rounds)}`}
                  {!p.agent_can_fix && " · the agent can't change its cause"}
                </p>
                <details>
                  <summary>Technical details</summary>
                  <p className="small"><code>{p.key}</code></p>
                  {p.files_changed.length > 0 && <p className="small">Files: {p.files_changed.join(", ")}</p>}
                  {p.commit && <p className="small">Commit {p.commit}</p>}
                </details>
              </div>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

function Pages({ view }: { view: RunView }) {
  if (!view.pages.length) {
    return <p className="muted">No page has been compared with Tableau yet. Pages are judged only when the run has their screenshots.</p>;
  }
  return (
    <div className="page-cards">
      {view.pages.map((page) => {
        const latest = page.rounds[page.rounds.length - 1];
        return (
          <a key={page.name} className="page-card" href={`#/run/${encodeURIComponent(view.summary.key)}/page/${encodeURIComponent(page.name)}`}>
            <div className="thumb">
              {latest?.capture && page.page_id ? (
                <img src={captureUrl(view.summary.key, page.page_id, latest.round)} alt={`Power BI: ${page.name}`} loading="lazy" />
              ) : (
                <span className="muted small">{page.references ? "Not captured yet" : "No Tableau screenshots"}</span>
              )}
            </div>
            <strong>{page.name}</strong>
            <span className="muted small">
              {latest ? `Judge ${latest.score ?? "–"}/10 after ${latest.round ? `round ${latest.round}` : "the first look"} · ${latest.findings.length} findings` : "Not judged"}
            </span>
          </a>
        );
      })}
    </div>
  );
}

function Rounds({ view }: { view: RunView }) {
  const [diff, setDiff] = useState<Record<string, string>>({});
  if (!view.rounds.length) return <p className="muted">No round has finished yet.</p>;
  const load = (round: number, full: boolean) =>
    get<string>(`/api/runs/${view.summary.key}/rounds/${round}/diff`, { full: full ? "true" : undefined }).then((text) =>
      setDiff((d) => ({ ...d, [`${round}-${full}`]: text || "No commit for this round." })),
    );
  return (
    <ol className="rounds">
      {[...view.rounds].reverse().map((r) => (
        <li key={r.round}>
          <h3>
            Round {r.round}
            <span className="muted small"> · {r.resolved.length} resolved · {r.new.length} new · {r.open} still open{!r.opened && " · Desktop didn't open the project"}</span>
          </h3>
          {r.summary && <p>{r.summary}</p>}
          {r.said.length > 0 && (
            <ul className="said">
              {r.said.map((s) => (
                <li key={s.key}>
                  <span className={`verdict ${s.verdict}`}>{s.verdict}</span> <strong>{s.key.replace("::", " · ")}</strong>
                  <span className="muted"> {s.said}</span>
                </li>
              ))}
            </ul>
          )}
          <div className="round-actions">
            <button className="small" onClick={() => load(r.round, false)}>Files changed ({r.changed.length})</button>
            <button className="small" onClick={() => load(r.round, true)}>Full diff</button>
          </div>
          {diff[`${r.round}-false`] && <pre className="diff">{diff[`${r.round}-false`]}</pre>}
          {diff[`${r.round}-true`] && <pre className="diff">{diff[`${r.round}-true`]}</pre>}
        </li>
      ))}
    </ol>
  );
}

function ActivityFeed({ view }: { view: RunView }) {
  const [details, setDetails] = useState(false);
  if (!view.activity.length) {
    return <p className="muted">No live record for this run (runs before 15 Dec didn't keep one).</p>;
  }
  return (
    <div>
      <label className="toggle">
        <input type="checkbox" checked={details} onChange={(e) => setDetails(e.target.checked)} /> Show technical details
      </label>
      <ul className="activity">
        {view.activity.map((a, i) => (
          <li key={i} className={a.level}>
            <time>{clock(a.at)}</time>
            <span>
              {a.text}
              {details && a.detail && <code className="detail">{a.detail}</code>}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}
