// The frontend talks only to the Querious backend API (ARCHITECTURE §4), over relative
// paths. In development Vite proxies them to the FastAPI server (vite.config.ts).

export interface ColumnProfile {
  name: string;
  type: string; // the DuckDB type inferred at load, e.g. VARCHAR, BIGINT, DOUBLE, DATE
}

export interface TableProfile {
  name: string;
  row_count: number;
  columns: ColumnProfile[];
}

/** The stored profile of the active dataset (GET /datasets/active and the load endpoints). */
export interface Dataset {
  name: string;
  kind: "upload" | "sample";
  loaded_at: string;
  fingerprint: string;
  tables: TableProfile[];
  /** table -> column -> example values (text columns only), shown locally on screen 2. */
  examples: Record<string, Record<string, string[]>>;
}

export interface Term {
  name: string;
  description: string;
}

export interface SemanticLayer {
  dataset_key: string;
  version: string;
  terms: Term[];
}

/** A rejection with the backend's plain-English message and its machine reason. */
export class ApiError extends Error {
  readonly reason: string;

  constructor(message: string, reason: string) {
    super(message);
    this.name = "ApiError";
    this.reason = reason;
  }
}

export const UNREACHABLE_MESSAGE =
  "Querious could not reach its local server. Check that the backend is running, then try again.";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, init);
  } catch {
    throw new ApiError(UNREACHABLE_MESSAGE, "unreachable");
  }
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) {
    const detail = (body as { detail?: unknown } | null)?.detail;
    if (detail && typeof detail === "object" && !Array.isArray(detail)) {
      const { message, reason } = detail as { message?: unknown; reason?: unknown };
      if (typeof message === "string") {
        throw new ApiError(message, typeof reason === "string" ? reason : "error");
      }
    }
    throw new ApiError(`The request was not completed (HTTP ${response.status}). Try again.`, "error");
  }
  return body as T;
}

export async function getActiveDataset(): Promise<Dataset | null> {
  const body = await request<{ dataset: Dataset | null }>("/datasets/active");
  return body.dataset;
}

export async function uploadCsv(file: File): Promise<Dataset> {
  const form = new FormData();
  form.append("file", file);
  const body = await request<{ dataset: Dataset }>("/datasets/upload", { method: "POST", body: form });
  return body.dataset;
}

export async function loadSample(): Promise<Dataset> {
  const body = await request<{ dataset: Dataset }>("/datasets/sample", { method: "POST" });
  return body.dataset;
}

/** The active dataset's business terms; null when no dataset is active. Read-only (US-12). */
export async function getTerms(): Promise<SemanticLayer | null> {
  const body = await request<{ semantic_layer: SemanticLayer | null }>("/semantic/terms");
  return body.semantic_layer;
}

// --- questions (Issue #23; OD-6, AR-12) ---------------------------------------------------

/** The four stages a run reports while it works (AR-12). */
export type Stage = "understanding" | "planning" | "checking" | "running";

/** The finished answer. It never holds SQL or the raw plan (RC-13). */
export interface Answer {
  status: "answered" | "empty";
  headline: string | null;
  summary: string | null;
  message: string | null;
  how_i_read: string[];
  plan_steps: string[];
  columns: string[];
  rows: unknown[][];
  row_count: number;
  truncated: boolean;
  /** The meaning chosen on the Clarify screen, when there was a choice (Issue #27). */
  chosen_meaning?: Meaning | null;
  /** The business terms the plan used, with their definitions (Issue #6). */
  terms?: { name: string; description: string }[];
  /** Up to three schema-validated follow-up questions (Issue #41, RC-21). */
  follow_ups?: FollowUp[];
}

/** A follow-up question built locally from the checked plan and the schema (RC-21). */
export interface FollowUp {
  question: string;
  /** What it uses, e.g. "orders.amount · orders.status". */
  basis: string;
}

/** Screen 7's evidence, built by the backend from the audit log (Issue #6; H10, AR-7). */
export interface Verification {
  level: "high" | "medium" | "low" | "not_available";
  label: string;
  reasons: string[];
  note: string | null;
  blocked_by: string[];
  policy_version: string;
}

export interface DataUsed {
  dataset: string | null;
  sources: string[];
  columns: string[];
  rows_considered: number | null;
  per_source: { table: string; rows: number }[] | null;
  returned_rows: number;
  truncated: boolean;
  filters: string[];
  fingerprint: string | null;
  complete: boolean;
}

export interface CheckShown {
  check: string;
  name: string;
  outcome: string;
  outcome_label: string;
  mandatory: boolean;
  detail: string | null;
}

export interface HowIGotThis {
  risk_class: string | null;
  risk_label: string | null;
  risk_reasons: string[];
  check_groups: { group: string; title: string; checks: CheckShown[] }[];
  sql: string | null;
  policies: { risk_policy: string | null; check_registry: string | null; trust_policy: string | null };
}

export interface Evidence {
  attempt: number;
  record: { question_id: string; attempt: number; sequence: number | null; recorded_at: string };
  verification: Verification;
  data_used: DataUsed | null;
  how: HowIGotThis;
}

/** One meaning of a question, in templated words (H9): its measure, grouping and time period. */
export interface Meaning {
  measure: string;
  grouping: string | null;
  time_period: string | null;
}

/** One of the two or three checked meanings offered on the Clarify screen (Issue #26). */
export interface Alternative extends Meaning {
  id: number;
}

export interface Failure {
  reason: string;
  message: string;
  tried: Stage[];
  /** A templated, schema-valid way to ask instead (TMP-20); null for service errors. */
  rephrasing?: string | null;
}

/** One planning attempt of a failed run: where it stopped and whether it ran a query. */
export interface AttemptRecord {
  attempt: number;
  stage: Stage;
  reason: string;
  ran_query: boolean;
}

/**
 * The capability and risk preview (TMP-26, Issue #36): what the checked plan will do, its risk
 * class, a short reason and the checks that class adds. Templated text only; no SQL, no values,
 * no promise of accuracy or speed (RC-20).
 */
export interface PlanPreview {
  attempt: number;
  operations: string[];
  risk_class: "low" | "medium" | "high";
  risk_label: string;
  reason: string;
  extra_checks: string[];
}

export type QuestionStatus =
  // attempt / max_attempts: the planning attempt, for "Attempt n of 3" (TMP-19); null before planning.
  // preview: the checked plan's operations and risk class, before the query runs (#36); null before.
  | {
      question_id: string;
      state: "working";
      stage: Stage;
      attempt?: number | null;
      max_attempts?: number;
      preview?: PlanPreview | null;
    }
  | { question_id: string; state: "done"; stage: Stage; answer: Answer }
  | {
      question_id: string;
      state: "failed";
      stage: Stage | null;
      attempt?: number | null;
      max_attempts?: number;
      /** How each attempt ended, and how many ran a query (screen 8, Issue #30). */
      attempts?: AttemptRecord[];
      queries_run?: number;
      failure: Failure;
    }
  // The question has more than one meaning; nothing has run yet (H7, P-2).
  | { question_id: string; state: "clarify"; stage: Stage; alternatives: Alternative[] };

/** How often the browser asks for the stage (OD-6: about every 500 ms). */
export const POLL_INTERVAL_MS = 500;

export async function askQuestion(question: string): Promise<string> {
  const body = await request<{ question_id: string }>("/questions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question }),
  });
  return body.question_id;
}

/**
 * Send the Clarify choice: an alternative's `id`, or null for "None of these, rephrase",
 * which runs nothing. The run then goes on and is polled as before.
 */
export async function chooseMeaning(questionId: string, alternativeId: number | null): Promise<void> {
  await request<{ question_id: string }>(`/questions/${encodeURIComponent(questionId)}/selection`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ alternative_id: alternativeId }),
  });
}

/** The recorded evidence for a finished question, or null if none was recorded (Issue #6). */
export async function getEvidence(questionId: string): Promise<Evidence | null> {
  const body = await request<{ evidence: Evidence | null }>(`/questions/${encodeURIComponent(questionId)}/evidence`);
  return body.evidence;
}

/** One attempt in the correction replay, as recorded in the audit log (Issue #38, RC-22). */
export interface ReplayStep {
  attempt: number;
  stage: Stage;
  stage_label: string;
  label: "not_executed" | "executed_failed_checks" | "answer_released";
  outcome: string;
  reason: string;
  error: string | null;
  failed_checks: string[];
  plan_change: string[];
  /** Only when the attempt's query actually reached the database. */
  sql: string | null;
}

export interface Replay {
  attempts: ReplayStep[];
  total: number;
  outcome: { state: string; text: string } | null;
  note: string;
}

/** The correction replay: read from the audit log, no model call, no query (Issue #38). */
export async function getReplay(questionId: string): Promise<Replay> {
  const body = await request<{ replay: Replay }>(`/questions/${encodeURIComponent(questionId)}/replay`);
  return body.replay;
}

/** One History row (screen 9; Issue #39), read from the local audit log. */
export interface HistoryRow {
  question_id: string;
  question: string;
  asked_at: string;
  state: "answered" | "empty" | "failed" | "clarify" | null;
  status: string;
  support: string | null;
  clarified: string | null;
  rating: "correct" | "incorrect" | null;
  rating_label: string;
  dataset_fingerprint: string | null;
}

export async function getHistory(): Promise<HistoryRow[]> {
  const body = await request<{ questions: HistoryRow[] }>("/history");
  return body.questions;
}

/** Reopen one question as recorded: nothing is rerun and no AI is called (POLICY P-7). */
export async function reopenQuestion(questionId: string): Promise<{ record: HistoryRow; status: QuestionStatus | null }> {
  return request(`/history/${encodeURIComponent(questionId)}`);
}

export type Rating = "correct" | "incorrect";

/** Rate a released answer: stored as a new audit event, nothing else changes (Issue #40, POLICY P-7). */
export async function rateAnswer(questionId: string, rating: Rating): Promise<Rating> {
  const body = await request<{ rating: Rating }>(`/questions/${encodeURIComponent(questionId)}/feedback`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ rating }),
  });
  return body.rating;
}

export async function getQuestion(questionId: string): Promise<QuestionStatus> {
  return request<QuestionStatus>(`/questions/${encodeURIComponent(questionId)}`);
}

/**
 * Poll a question about every 500 ms until it finishes. `onUpdate` gets every status,
 * including the last. Resolves with the finished status; `signal` stops polling.
 */
export async function pollQuestion(
  questionId: string,
  onUpdate: (status: QuestionStatus) => void,
  { intervalMs = POLL_INTERVAL_MS, signal }: { intervalMs?: number; signal?: AbortSignal } = {},
): Promise<QuestionStatus> {
  for (;;) {
    if (signal?.aborted) throw new DOMException("Polling stopped.", "AbortError");
    const status = await getQuestion(questionId);
    onUpdate(status);
    if (status.state !== "working") return status;
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
}
