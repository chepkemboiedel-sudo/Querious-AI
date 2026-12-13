// Issue #6 (TMP-27): screen 7, the Verification support and Data used cards, against a mocked API.
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import type { Answer, Evidence, QuestionStatus } from "./api";
import EvidenceCards from "./components/EvidenceCards";
import FailureScreen from "./components/FailureScreen";
import { SAMPLE, SAMPLE_TERMS, mockApi } from "./test-helpers";
import { expectAccessible } from "./a11y";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const ANSWER: Answer = {
  status: "answered",
  headline: "Highest total amount: Books",
  summary: null,
  message: null,
  how_i_read: ["Calculates the total of orders.amount, shown as 'total amount'.", "Only rows where orders.status is 'completed'."],
  plan_steps: ["Keep only the rows where orders.status is 'completed'.", "Add up orders.amount for each category."],
  columns: ["category", "total amount"],
  rows: [["Books", 10]],
  row_count: 1,
  truncated: false,
  terms: [{ name: "active customer", description: "A customer with an order in the last 90 days." }],
};

// The evidence exactly as the backend reads it from the audit record.
const SQL = 'SELECT "orders"."category", SUM("orders"."amount") AS "total amount" FROM "orders" GROUP BY "orders"."category" LIMIT 5000';
const NOTE = "Verification support is not a probability that the answer is correct.";

function evidence(level: Evidence["verification"]["level"], label: string, reasons: string[]): Evidence {
  return {
    attempt: 1,
    record: { question_id: "q1", attempt: 1, sequence: 14, recorded_at: "2026-12-12T04:00:00+00:00" },
    verification: { level, label, reasons, note: NOTE, blocked_by: [], policy_version: "trust-policy-v1" },
    data_used: {
      dataset: "Sample dataset",
      sources: ["orders", "customers"],
      columns: ["customers.city", "orders.amount", "orders.customer_id", "orders.status"],
      rows_considered: 1118,
      per_source: [
        { table: "orders", rows: 1118 },
        { table: "customers", rows: 402 },
      ],
      returned_rows: 4,
      truncated: false,
      filters: ["orders.status is 'completed'"],
      fingerprint: "fnv64:abc123",
      complete: true,
    },
    how: {
      risk_class: "high",
      risk_label: "High",
      risk_reasons: ["The plan combines tables through a declared join."],
      check_groups: [
        {
          group: "all",
          title: "Required for every query",
          checks: [
            { check: "schema_validation", name: "The plan matches the schema and the business definitions", outcome: "passed", outcome_label: "Passed", mandatory: true, detail: null },
            { check: "read_only_safety", name: "The query is a single read-only SELECT", outcome: "passed", outcome_label: "Passed", mandatory: true, detail: null },
            { check: "impossible_percentage", name: "No percentage is below 0 or above 100", outcome: "passed", outcome_label: "Passed", mandatory: false, detail: null },
          ],
        },
        {
          group: "high",
          title: "Added for High risk",
          checks: [
            { check: "reconciliation", name: "The groups add up to an independent recount", outcome: "warning", outcome_label: "Warning", mandatory: true, detail: "The groups could not be checked against the total." },
          ],
        },
      ],
      sql: SQL,
      policies: { risk_policy: "risk-policy-v1", check_registry: "check-registry-v4", trust_policy: "trust-policy-v1" },
    },
  };
}

const HIGH = evidence("high", "High", ["Your question had one clear meaning.", "Every required check passed.", "No correction was needed, and no warning remains."]);
const MEDIUM = evidence("medium", "Medium", ["Every required check passed.", "The plan was corrected before this answer."]);
const LOW = evidence("low", "Low", ["Every required check passed.", "A check left a warning (reconciliation): The groups could not be checked against the total."]);

function show(ev: Evidence | null) {
  mockApi({ "GET /questions/q1/evidence": { body: { question_id: "q1", evidence: ev } } });
  return render(<EvidenceCards questionId="q1" answer={ANSWER} />);
}

describe("Issue #6: the Verification support card", () => {
  it.each([
    ["High", HIGH],
    ["Medium", MEDIUM],
    ["Low", LOW],
  ])("shows %s with its recorded reasons and the not-a-probability note", async (label, ev) => {
    show(ev);
    const card = await screen.findByRole("region", { name: "Verification support" });
    expect(within(card).getByTestId("support-level")).toHaveTextContent(label);
    for (const reason of ev.verification.reasons) expect(within(card).getByText(reason)).toBeInTheDocument();
    expect(within(card).getByText(NOTE)).toBeInTheDocument();
  });

  it("writes the level out as text, not by colour alone", async () => {
    show(LOW);
    const level = await screen.findByTestId("support-level");
    expect(level.textContent).toBe("Low");
    expect(level.className).toContain("support-low");
  });

  it("has a place for the correction replay (TMP-29)", async () => {
    show(MEDIUM);
    const card = await screen.findByRole("region", { name: "Verification support" });
    expect(within(card).getByTestId("replay-slot")).toBeInTheDocument();
  });

  it("shows Not available on the failure screen instead of a score", async () => {
    const reasons = ["Which data the answer used could not be fully recorded (rows considered)."];
    mockApi({
      "GET /questions/q1/evidence": {
        body: { question_id: "q1", evidence: { ...evidence("not_available", "Not available", reasons), data_used: null } },
      },
    });
    const status: Extract<QuestionStatus, { state: "failed" }> = {
      question_id: "q1",
      state: "failed",
      stage: "running",
      attempt: 1,
      max_attempts: 3,
      attempts: [{ attempt: 1, stage: "running", reason: "provenance_incomplete", ran_query: true }],
      queries_run: 1,
      failure: { reason: "provenance_incomplete", message: "There is no answer to show.", tried: ["understanding", "planning", "checking", "running"] },
    };
    render(<FailureScreen question="Total?" status={status} onRephrase={() => {}} onTryAgain={() => {}} onAsk={() => {}} onSeeData={() => {}} />);
    const card = await screen.findByRole("region", { name: "Verification support" });
    expect(within(card).getByTestId("support-level")).toHaveTextContent("Not available");
    expect(within(card).getByText(reasons[0])).toBeInTheDocument();
    expect(within(card).getByText(NOTE)).toBeInTheDocument();
    expect(within(card).queryByTestId("not-assessed")).toBeNull();
    expect(card.textContent).not.toMatch(/\d/);
  });

  it("on a failure with no recorded assessment, says none was assessed and presents no recorded reasons", async () => {
    mockApi({ "GET /questions/q2/evidence": { body: { question_id: "q2", evidence: null } } });
    const status: Extract<QuestionStatus, { state: "failed" }> = {
      question_id: "q2",
      state: "failed",
      stage: "planning",
      attempt: 3,
      max_attempts: 3,
      attempts: [1, 2, 3].map((n) => ({ attempt: n, stage: "planning" as const, reason: "plan_invalid", ran_query: false })),
      queries_run: 0,
      failure: { reason: "plan_invalid", message: "The plan could not be checked.", tried: ["understanding", "planning"] },
    };
    render(<FailureScreen question="Total?" status={status} onRephrase={() => {}} onTryAgain={() => {}} onAsk={() => {}} onSeeData={() => {}} />);
    expect(screen.queryByRole("region", { name: "Verification support" })).toBeNull(); // nothing before the record loads
    const card = await screen.findByRole("region", { name: "Verification support" });
    expect(within(card).getByTestId("not-assessed")).toHaveTextContent("no verification support was assessed");
    expect(within(card).queryByRole("list")).toBeNull();
    expect(within(card).queryByText(NOTE)).toBeNull();
  });

  it("shows no placeholder when nothing was recorded", async () => {
    show(null);
    expect(await screen.findByRole("status")).toHaveTextContent("could not be loaded");
    expect(screen.queryByRole("region", { name: "Verification support" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Data used" })).toBeNull();
  });
});

describe("Issue #6: the Data used card and How I got this", () => {
  it("lists the recorded sources, columns, rows considered and filters", async () => {
    show(HIGH);
    const card = await screen.findByRole("region", { name: "Data used" });
    expect(within(card).getByText("orders + customers (Sample dataset)")).toBeInTheDocument();
    expect(within(card).getByText("customers.city, orders.amount, orders.customer_id, orders.status")).toBeInTheDocument();
    expect(within(card).getByText("1,118 rows before grouping")).toBeInTheDocument();
    expect(within(card).getByText("orders.status is 'completed'")).toBeInTheDocument();
  });

  it("keeps the SQL and plan inside How I got this, and expands it from a keyboard-reachable button", async () => {
    show(HIGH);
    const button = await screen.findByRole("button", { name: "How I got this" });
    expect(screen.queryByTestId("executed-sql")).toBeNull(); // SQL only inside "How I got this" (RC-13)
    expect(button.tagName).toBe("BUTTON");
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(button).toHaveAttribute("aria-controls", "how-i-got-this");
    button.focus();
    expect(document.activeElement).toBe(button);
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    const details = document.getElementById("how-i-got-this");
    expect(details).not.toBeNull();
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-expanded", "false");
  });

  it("expands the interpretation, terms, plan, risk class, risk-grouped checks and SQL", async () => {
    show(LOW);
    fireEvent.click(await screen.findByRole("button", { name: "How I got this" }));
    const details = document.getElementById("how-i-got-this")!;
    const d = within(details);
    expect(d.getByText(ANSWER.how_i_read[0])).toBeInTheDocument();
    expect(d.getByText("active customer")).toBeInTheDocument();
    expect(d.getByText(ANSWER.plan_steps[1])).toBeInTheDocument();
    expect(d.getByRole("heading", { name: "High risk" })).toBeInTheDocument();
    expect(within(d.getByTestId("checks-all")).getByRole("heading", { name: "Required for every query" })).toBeInTheDocument();
    expect(within(d.getByTestId("checks-high")).getByText("Warning")).toBeInTheDocument();
    expect(d.getByText("orders: 1,118 rows · customers: 402 rows")).toBeInTheDocument();
    expect(d.getByTestId("audit-record")).toHaveTextContent("Question q1, attempt 1, event 14, recorded 2026-12-12T04:00:00+00:00");
  });

  it("shows the SQL and provenance exactly as in the audit record", async () => {
    show(HIGH);
    fireEvent.click(await screen.findByRole("button", { name: "How I got this" }));
    expect(screen.getByTestId("executed-sql").textContent).toBe(HIGH.how.sql);
    expect(screen.getByText(HIGH.data_used!.fingerprint!)).toBeInTheDocument();
    expect(screen.getByText(`${HIGH.data_used!.returned_rows} rows`)).toBeInTheDocument();
    for (const filter of HIGH.data_used!.filters) expect(screen.getByText(filter)).toBeInTheDocument();
  });
});

describe("Issue #6: no confidence percentage anywhere", () => {
  it.each([
    ["High", HIGH],
    ["Medium", MEDIUM],
    ["Low", LOW],
  ])("%s: no percent sign, confidence or accuracy in the rendered cards", async (_label, ev) => {
    const { container } = show(ev);
    fireEvent.click(await screen.findByRole("button", { name: "How I got this" }));
    const text = container.textContent ?? "";
    // "percentage" may appear only as the name of the impossible-percentage data check.
    expect(text).toContain("No percentage is below 0 or above 100");
    expect(text).not.toMatch(/%|confidence|accuracy|\d\s*per ?cent/i);
  });
});

describe("Issue #6: the cards sit directly below the answer", () => {
  it("shows the Answer, then Verification support, then Data used", async () => {
    vi.useFakeTimers();
    const done: QuestionStatus = { question_id: "q1", state: "done", stage: "running", answer: ANSWER };
    mockApi({
      "GET /datasets/active": { body: { dataset: SAMPLE } },
      "GET /semantic/terms": { body: { semantic_layer: SAMPLE_TERMS } },
      "POST /questions": { status: 202, body: { question_id: "q1" } },
      "GET /questions/q1": { body: done },
      "GET /questions/q1/evidence": { body: { question_id: "q1", evidence: HIGH } },
    });
    render(<App />);
    await act(() => vi.advanceTimersByTimeAsync(0));
    fireEvent.click(screen.getByRole("button", { name: "Ask" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Ask your data" }), { target: { value: "Total by category?" } });
    fireEvent.click(screen.getByRole("button", { name: /Ask question/ }));
    await act(() => vi.advanceTimersByTimeAsync(500));

    const headings = screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent);
    const answer = headings.indexOf("Answer");
    expect(answer).toBeGreaterThanOrEqual(0);
    expect(headings.slice(answer + 1, answer + 3)).toEqual(["Verification support", "Data used"]);
  });
});

describe("Accessibility scan (Issue #43, RC-14)", () => {
  it.each([["High", HIGH], ["Medium", MEDIUM], ["Low", LOW]] as const)(
    "the evidence cards (%s support) pass the WCAG 2.1 A/AA scan and the keyboard check",
    async (_, ev) => {
      show(ev);
      await screen.findByRole("region", { name: "Verification support" });
      await expectAccessible();
    },
  );
});
