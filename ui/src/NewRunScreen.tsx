import { useEffect, useState } from "react";
import { get, post, type Browse, type Check } from "./api";
import { go } from "./nav";

// Start a migration: the workbook, its screenshots, a budget and the rounds. The full setup
// wizard (uploads, unticking sheets) comes later (BACKLOG).
export function NewRunScreen() {
  const [workbook, setWorkbook] = useState("");
  const [screenshots, setScreenshots] = useState("");
  const [budget, setBudget] = useState("3");
  const [rounds, setRounds] = useState("5");
  const [refine, setRefine] = useState(true);
  const [packaged, setPackaged] = useState(false);
  const [packagedTouched, setPackagedTouched] = useState(false);
  const [check, setCheck] = useState<Check | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [picking, setPicking] = useState<"workbook" | "screenshots" | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setCheck(null);
    setProblem(null);
    if (!workbook) return;
    const timer = window.setTimeout(() => {
      get<Check>("/api/check", { workbook, screenshots: screenshots || undefined })
        .then((c) => {
          setCheck(c);
          if (!packagedTouched) setPackaged(c.packaged);  // a .twbx: its packaged data, unless told otherwise
        })
        .catch((e) => setProblem(String(e.message ?? e)));
    }, 300);
    return () => window.clearTimeout(timer);
  }, [workbook, screenshots, packagedTouched]);

  const missing = check?.pages.filter((p) => p.screenshots === 0) ?? [];
  const start = () => {
    setBusy(true);
    setProblem(null);
    post<{ key: string }>("/api/runs", {
      workbook,
      screenshots: screenshots || null,
      budget: budget ? Number(budget) : null,
      rounds: refine && rounds ? Number(rounds) : null,
      refine,
      packaged_data: packaged,
    })
      .then((r) => go("run", r.key))
      .catch((e) => setProblem(String(e.message ?? e)))
      .finally(() => setBusy(false));
  };

  return (
    <section className="page narrow">
      <a href="#/" className="back">← Runs</a>
      <div className="heading">
        <h1>New migration</h1>
        <p className="muted">The run starts in its own process: you can close this window and come back to it.</p>
      </div>
      <form className="form" onSubmit={(e) => { e.preventDefault(); start(); }}>
        <label htmlFor="workbook">Tableau workbook (.twb or .twbx)</label>
        <div className="pick">
          <input id="workbook" value={workbook} onChange={(e) => setWorkbook(e.target.value)} placeholder="C:\…\workbook.twbx" />
          <button type="button" onClick={() => setPicking(picking === "workbook" ? null : "workbook")}>Browse</button>
        </div>
        {picking === "workbook" && (
          <Picker start={workbook} want="workbook" onPick={(p) => { setWorkbook(p); setPicking(null); }} />
        )}

        <label htmlFor="screenshots">Tableau screenshots folder: one subfolder per sheet or dashboard, named after it</label>
        <div className="pick">
          <input id="screenshots" value={screenshots} onChange={(e) => setScreenshots(e.target.value)} placeholder="Optional, but pages without screenshots are never compared" />
          <button type="button" onClick={() => setPicking(picking === "screenshots" ? null : "screenshots")}>Browse</button>
        </div>
        {picking === "screenshots" && (
          <Picker start={screenshots || workbook} want="folder" onPick={(p) => { setScreenshots(p); setPicking(null); }} />
        )}

        {check && (
          <div className="check">
            <h2>The pages it will make</h2>
            <ul>
              {check.pages.map((p) => (
                <li key={p.name} className={p.screenshots ? "" : "missing"}>
                  <strong>{p.name}</strong> <span className="muted">{p.kind === "tooltip" ? "tooltip page" : p.kind}</span>
                  <span className="tag">{p.screenshots ? `${p.screenshots} screenshot${p.screenshots > 1 ? "s" : ""}` : "no screenshot: never compared"}</span>
                </li>
              ))}
            </ul>
            {missing.length > 0 && screenshots && (
              <p className="warn-text">{missing.length} of {check.pages.length} pages have no screenshot, so the judge won't compare them with Tableau.</p>
            )}
            {check.not_judged.length > 0 && (
              <p className="muted">
                Not judged on their own, as they are visuals on a dashboard: screenshots of {check.not_judged.join(", ")}.
              </p>
            )}
            {check.unmatched.length > 0 && (
              <p className="warn-text">Folders named after no sheet (misnamed?): {check.unmatched.join(", ")}</p>
            )}
            {check.loose.length > 0 && <p className="warn-text">Images not in a page's folder: {check.loose.join(", ")}</p>}
          </div>
        )}

        <div className="grid2">
          <div>
            <label htmlFor="budget">Budget (USD)</label>
            <input id="budget" type="number" min="0" step="0.5" value={budget} onChange={(e) => setBudget(e.target.value)} />
            <p className="muted small">Spent, the run pauses before its next round and asks for more. A round in progress finishes.</p>
          </div>
          <div>
            <label htmlFor="rounds">Rounds of fixes</label>
            <input id="rounds" type="number" min="1" max="20" value={rounds} disabled={!refine} onChange={(e) => setRounds(e.target.value)} />
          </div>
        </div>
        <label className="toggle">
          <input type="checkbox" checked={refine} onChange={(e) => setRefine(e.target.checked)} /> Refine: let the agents fix what the first pass got wrong
        </label>
        <label className="toggle">
          <input type="checkbox" checked={packaged} onChange={(e) => { setPackaged(e.target.checked); setPackagedTouched(true); }} /> Use the data packaged in the workbook (a .twbx's extract) instead of its own connections
        </label>
        {problem && <p className="error">{problem}</p>}
        <div>
          <button className="primary" type="submit" disabled={busy || !workbook || !check}>Start the migration</button>
        </div>
      </form>
    </section>
  );
}

function Picker({ start, want, onPick }: { start: string; want: "workbook" | "folder"; onPick: (path: string) => void }) {
  const [listing, setListing] = useState<Browse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const open = (path?: string) =>
    get<Browse>("/api/browse", { path })
      .then((b) => { setListing(b); setError(null); })
      .catch((e) => setError(String(e.message ?? e)));
  useEffect(() => {
    open(start || undefined);
  }, []);
  if (error) return <p className="error">{error}</p>;
  if (!listing) return <p className="muted">Loading…</p>;
  return (
    <div className="picker">
      <div className="picker-head">
        <code>{listing.path}</code>
        {want === "folder" && <button type="button" className="primary small" onClick={() => onPick(listing.path)}>Use this folder</button>}
      </div>
      <ul>
        {listing.parent && (
          <li><button type="button" onClick={() => open(listing.parent!)}>↑ Up</button></li>
        )}
        {listing.entries
          .filter((e) => want === "workbook" || e.kind === "folder")
          .map((e) => (
            <li key={e.path}>
              <button type="button" className={e.kind} onClick={() => (e.kind === "folder" ? open(e.path) : onPick(e.path))}>
                {e.kind === "folder" ? "▸ " : ""}{e.name}
              </button>
            </li>
          ))}
      </ul>
    </div>
  );
}
