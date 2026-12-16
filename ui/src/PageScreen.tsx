import { useEffect, useState } from "react";
import { captureUrl, referenceUrl } from "./api";
import { useRun } from "./hooks";
import { SevBadge, SeverityLegend } from "./Severity";

// One page: the Tableau screenshot beside the Power BI capture, round by round, with what the
// judge found.
export function PageScreen({ runKey, page }: { runKey: string; page: string }) {
  const { view, error } = useRun(runKey);
  const found = view?.pages.find((p) => p.name === page);
  const rounds = found?.rounds ?? [];
  const [index, setIndex] = useState<number | null>(null);
  const [shot, setShot] = useState(0);
  useEffect(() => {
    if (index === null && rounds.length) setIndex(rounds.length - 1);
  }, [rounds.length, index]);

  if (error && !view) return <section className="page"><p className="error">{error}</p></section>;
  if (!view) return <section className="page"><p className="muted">Loading…</p></section>;
  if (!found) {
    return (
      <section className="page">
        <a href={`#/run/${encodeURIComponent(runKey)}/pages`} className="back">← {view.summary.name}</a>
        <p className="muted">No page called “{page}” in this run.</p>
      </section>
    );
  }
  const current = index !== null ? rounds[Math.min(index, rounds.length - 1)] : undefined;
  return (
    <section className="page">
      <a href={`#/run/${encodeURIComponent(runKey)}/pages`} className="back">← {view.summary.name}</a>
      <div className="heading">
        <h1>{found.name}</h1>
        {current && (
          <p className="muted">
            Judge {current.score ?? "–"}/10 after {current.round ? `round ${current.round}` : "the first look"}
          </p>
        )}
      </div>
      {rounds.length > 1 && (
        <label className="slider">
          <span>{rounds[0].round === 0 ? "First look" : `Round ${rounds[0].round}`}</span>
          <input type="range" min={0} max={rounds.length - 1} value={index ?? 0}
                 onChange={(e) => setIndex(Number(e.target.value))} aria-label="Round" />
          <span>Round {rounds[rounds.length - 1].round}</span>
        </label>
      )}
      <div className="compare">
        <figure>
          <figcaption>Tableau</figcaption>
          {found.references > 0 ? (
            <img src={referenceUrl(runKey, found.name, Math.min(shot, found.references - 1))} alt={`Tableau: ${found.name}`} />
          ) : (
            <div className="no-picture">No Tableau screenshot</div>
          )}
          {found.references > 1 && (
            <div className="shots">
              {Array.from({ length: found.references }, (_, i) => (
                <button key={i} className={`chip ${i === shot ? "on" : ""}`} onClick={() => setShot(i)}>{i + 1}</button>
              ))}
            </div>
          )}
        </figure>
        <figure>
          <figcaption>Power BI{current ? ` · ${current.round ? `round ${current.round}` : "first look"}` : ""}</figcaption>
          {current?.capture && found.page_id ? (
            <img src={captureUrl(runKey, found.page_id, current.round)} alt={`Power BI: ${found.name}`} />
          ) : (
            <div className="no-picture">No capture kept for this round</div>
          )}
        </figure>
      </div>
      {current && (
        <div className="findings">
          {current.summary && <p>{current.summary}</p>}
          <h2>What the judge found</h2>
          {current.findings.length === 0 && <p className="muted">Nothing.</p>}
          {current.findings.length > 0 && <SeverityLegend scale={view.severities} note={view.severity_note} />}
          <ul>
            {current.findings.map((f) => (
              <li key={f.key}>
                <SevBadge name={`S${f.severity}`} scale={view.severities} /> <strong>{f.check.replace(/^judge: /, "")}</strong>
                <span> {f.note}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}
