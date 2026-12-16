import { useEffect, useState } from "react";
import { get, runUrl, type RunSummary, type RunView } from "./api";

// A run, live: its view first, then again each time its folder changes (the server's SSE stream).
export function useRun(key: string): { view: RunView | null; error: string | null; live: boolean } {
  const [view, setView] = useState<RunView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [live, setLive] = useState(false);
  useEffect(() => {
    let closed = false;
    get<RunView>(runUrl(key))
      .then((v) => !closed && setView(v))
      .catch((e) => !closed && setError(String(e.message ?? e)));
    const source = new EventSource(`${runUrl(key)}/stream`);
    source.addEventListener("run", (event) => {
      setView(JSON.parse((event as MessageEvent).data));
      setLive(true);
      setError(null);
    });
    source.onerror = () => setLive(false);
    return () => {
      closed = true;
      source.close();
    };
  }, [key]);
  return { view, error, live };
}

// The list of runs, read again every few seconds.
export function useRuns(): { runs: RunSummary[] | null; error: string | null } {
  const [runs, setRuns] = useState<RunSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let closed = false;
    const load = () =>
      get<RunSummary[]>("/api/runs")
        .then((r) => {
          if (!closed) {
            setRuns(r);
            setError(null);
          }
        })
        .catch((e) => !closed && setError(String(e.message ?? e)));
    load();
    const timer = window.setInterval(load, 3000);
    return () => {
      closed = true;
      window.clearInterval(timer);
    };
  }, []);
  return { runs, error };
}

// A clock that ticks, for "running for 3 min".
export function useTick(ms = 1000): number {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), ms);
    return () => window.clearInterval(timer);
  }, [ms]);
  return now;
}
