import type { RunSummary } from "./api";
import { money, when } from "./format";
import { useRuns } from "./hooks";
import { go } from "./nav";

export function StatusPill({ run }: { run: Pick<RunSummary, "status" | "status_text"> }) {
  return <span className={`pill ${run.status}`}>{run.status_text}</span>;
}

export function RunsScreen() {
  const { runs, error } = useRuns();
  return (
    <section className="page">
      <div className="heading">
        <h1>Runs</h1>
        <p className="muted">Every migration in the runs folder, newest first. A run keeps going when this window closes.</p>
      </div>
      {error && <p className="error">Can't reach the t2pbi server: {error}</p>}
      {runs && runs.length === 0 && (
        <div className="empty">
          <h2>No runs yet</h2>
          <p>Start one from a Tableau workbook and its screenshots.</p>
          <a href="#/new" className="button primary">
            New migration
          </a>
        </div>
      )}
      {runs && runs.length > 0 && (
        <div className="scroll">
          <table className="runs">
            <thead>
              <tr>
                <th>Workbook</th>
                <th>Status</th>
                <th>Progress</th>
                <th>Spent</th>
                <th>Problems</th>
              </tr>
            </thead>
            <tbody>
              {runs.map((run) => (
                <tr key={run.key} onClick={() => go("run", run.key)} tabIndex={0}
                    onKeyDown={(e) => e.key === "Enter" && go("run", run.key)}>
                  <td>
                    <strong>{run.name}</strong>
                    <div className="muted small">{when(run.started)}</div>
                  </td>
                  <td>
                    <StatusPill run={run} />
                    <div className="muted small">{run.detail}</div>
                  </td>
                  <td>{run.refine ? `Round ${run.round} of ${run.rounds}` : "First pass only"}</td>
                  <td>
                    {money(run.spent, run.currency)}
                    {run.budget !== null && <span className="muted"> of {money(run.budget, run.currency)}</span>}
                  </td>
                  <td>
                    {run.problems.open} open · {run.problems.resolved} resolved
                    {run.problems.set_aside > 0 && ` · ${run.problems.set_aside} set aside`}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
