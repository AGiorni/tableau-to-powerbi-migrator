import { Fragment } from "react";
import type { Severity } from "./api";

// The severity scale for a reader new to it: the words come from the server (ui/words.py SEVERITIES).

function explain(name: string, scale: Severity[]): string | undefined {
  const s = scale.find((x) => x.name === name);
  return s && `${s.name}, ${s.label}: ${s.meaning}`;
}

// A problem's or finding's severity, with what it means on hover.
export function SevBadge({ name, scale }: { name: string; scale: Severity[] }) {
  return <span className={`sev ${name}`} title={explain(name, scale)}>{name}</span>;
}

// One line naming each step of the scale; open it for what each covers.
export function SeverityLegend({ scale, note }: { scale: Severity[]; note: string }) {
  if (!scale.length) return null;
  return (
    <details className="sev-legend">
      <summary>
        Severity:
        {scale.map((s) => (
          // The space before each key is where a narrow page wraps the line.
          <Fragment key={s.name}>
            {" "}
            <span className="sev-key"><span className={`sev ${s.name}`}>{s.name}</span> {s.label}</span>
          </Fragment>
        ))}
      </summary>
      <dl>
        {scale.map((s) => (
          <div key={s.name}>
            <dt><span className={`sev ${s.name}`}>{s.name}</span> {s.label[0].toUpperCase() + s.label.slice(1)}</dt>
            <dd>{s.meaning}</dd>
          </div>
        ))}
      </dl>
      <p className="small">{note}</p>
    </details>
  );
}
