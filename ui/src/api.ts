// The API's views, mirrored by hand from src/t2pbi/ui/runs.py (change both together), and the
// calls the screens make.

export type Status = "running" | "paused" | "interrupted" | "finished" | "failed" | "unknown";

export interface ProblemCounts {
  open: number;
  resolved: number;
  set_aside: number;
}

export interface RunSummary {
  id: string;
  key: string;
  folder: string;
  name: string;
  started: string | null;
  status: Status;
  status_text: string;
  detail: string;
  round: number;
  rounds: number;
  refine: boolean;
  spent: number | null;
  budget: number | null;
  currency: string;
  problems: ProblemCounts;
  can_resume: boolean;
  can_extend: boolean; // finished, and more rounds would have work (pipeline.check_more_rounds)
  resume_hint: string;
  pause_requested: boolean;
  updated: string | null;
}

export interface Stage {
  key: string;
  label: string;
  state: "done" | "now" | "paused" | "todo";
  seconds: number;
}

export interface Now {
  step: string;
  text: string;
  since: string | null;
  calls: number;
  max_calls: number;
}

export interface CostRow {
  step: string;
  label: string;
  cost: number;
  calls: number;
  tokens: number;
}

export interface Spending {
  spent: number;
  budget: number | null;
  currency: string;
  calls: number;
  tokens: number;
  cached: number;
  added: { at: string; amount: number }[];
  rows: CostRow[];
}

export interface PauseView {
  reason: string;
  reason_text: string;
  detail: string;
  next: string;
  finish: string;
  can_finish: boolean;
  summary: string | null;
}

export interface Signal {
  kind: "tried" | "came_back" | "no_progress" | "call_budget" | "llm";
  title: string;
  detail: string;
  keys: string[]; // the problems it is about; none for the run's own signals
  label: string; // the problem list's filter chip that lists them
}

export interface Activity {
  at: string;
  kind: string;
  text: string;
  detail: string;
  level: "info" | "warn" | "error";
}

export interface RoundView {
  round: number;
  summary: string;
  targets: string[];
  resolved: string[];
  new: string[];
  open: number;
  opened: boolean;
  commit: string | null;
  changed: string[];
  said: { key: string; verdict: string; said: string }[];
}

export interface Finding {
  key: string;
  check: string;
  severity: number | null;
  note: string;
}

export interface PageRound {
  round: number;
  capture: boolean;
  score: number | null;
  summary: string;
  findings: Finding[];
}

export interface PageView {
  name: string;
  page_id: string | null;
  references: number;
  rounds: PageRound[];
}

// A row of the problem list (src/t2pbi/refine/ledger.py).
export interface Problem {
  key: string;
  level: string;
  page: string;
  element: string;
  source: string;
  severity: string;
  description: string;
  found_in_round: number;
  status: "open" | "resolved" | "set aside";
  resolved_in_round: number | null;
  came_back_in_rounds: number[];
  targeted_in_rounds: number[];
  attempts: number;
  agent_said: string[];
  how_addressed: string;
  files_changed: string[];
  commit: string | null;
  why_not_resolved: string;
  agent_can_fix: boolean;
}

// What a finished run made, for whoever takes the work on (runs.Deliverable, runs.Result).
export interface Deliverable {
  kind: "project" | "handover" | "problems" | "data" | "history";
  title: string;
  what: string;
  path: string;
}

// What more rounds of a finished run would work on, and what a round has cost (runs.MoreRounds).
export interface MoreRounds {
  open: number;
  set_aside: number;
  plan: string;
  candidates: string[]; // the problems that can be picked instead: open first, then set aside
  picked_plan: string;
  per_round: number | null;
  cost: string;
  budgeted: boolean;
  currency: string;
}

export interface Result {
  headline: string;
  counts: string;
  start_here: string;
  deliverables: Deliverable[];
  more: MoreRounds | null;
}

// The handover brief as a page: HTML the server rendered with raw HTML off (runs.render_markdown).
export interface HandoverView {
  path: string;
  written: string;
  html: string;
}

export type Openable = "project" | "folder" | "handover" | "problems";

export interface RunView {
  summary: RunSummary;
  stages: Stage[];
  now: Now | null;
  spending: Spending | null;
  times: { label: string; seconds: number }[];
  pause: PauseView | null;
  problems: Problem[];
  rounds: RoundView[];
  pages: PageView[];
  signals: Signal[];
  activity: Activity[];
  pbip: string | null;
  result: Result | null;
  console: string;
  severities: Severity[]; // the legend for S0–S4
  severity_note: string;
}

export interface Severity {
  name: string; // "S1"
  label: string; // "missing or empty"
  meaning: string;
}

export interface CheckPage {
  name: string;
  kind: "dashboard" | "sheet" | "tooltip";
  screenshots: number;
}

export interface Check {
  pages: CheckPage[];
  not_judged: string[]; // screenshots of sheets that are only visuals on a dashboard
  unmatched: string[];
  loose: string[];
  screenshots_folder: boolean;
  packaged: boolean;
}

export interface Browse {
  path: string;
  parent: string | null;
  entries: { name: string; path: string; kind: "folder" | "workbook" }[];
}

export class ApiError extends Error {}

async function answer<T>(response: Response): Promise<T> {
  if (!response.ok) {
    let message = `${response.status} ${response.statusText}`;
    try {
      const body = await response.json();
      if (body?.detail) message = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    } catch {
      // not JSON: keep the status line
    }
    throw new ApiError(message);
  }
  const type = response.headers.get("content-type") ?? "";
  return (type.includes("json") ? response.json() : response.text()) as Promise<T>;
}

export function get<T>(path: string, params?: Record<string, string | undefined>): Promise<T> {
  const query = params
    ? "?" + new URLSearchParams(Object.entries(params).filter(([, v]) => v) as [string, string][]).toString()
    : "";
  return fetch(path + query).then((r) => answer<T>(r));
}

// Every change goes with the header the server asks of its own page.
export function post<T>(path: string, body?: unknown): Promise<T> {
  return fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-T2PBI": "1" },
    body: body === undefined ? undefined : JSON.stringify(body),
  }).then((r) => answer<T>(r));
}

export const runUrl = (key: string) => `/api/runs/${key}`;
// Open what a run made, on this machine; the server works out the path.
export const openItem = (key: string, what: Openable) => post<{ path: string }>(`/api/runs/${key}/open`, { what });
// Give a finished run more rounds; the server starts `t2pbi resume <out> --more-rounds N`.
// With problems picked, the rounds work on those only (`--problem KEY`, the owner's decision).
export const moreRounds = (key: string, rounds: number, addBudget: number | null, problems: string[] = []) =>
  post<{ ok: boolean }>(`/api/runs/${key}/more-rounds`, { rounds, add_budget: addBudget, problems });
export const captureUrl = (key: string, pageId: string, round: number) =>
  `/api/runs/${key}/capture/${encodeURIComponent(pageId)}/${round}`;
export const referenceUrl = (key: string, page: string, index: number) =>
  `/api/runs/${key}/reference/${index}?page=${encodeURIComponent(page)}`;
