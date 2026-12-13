// Issue #39 (TMP-30): screen 9 History and reopen, read from the local audit log.
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import type { HistoryRow, QuestionStatus } from "./api";
import { SAMPLE, SAMPLE_TERMS, mockApi } from "./test-helpers";
import { expectAccessible } from "./a11y";

const ANSWERED: HistoryRow = {
  question_id: "q1", question: "Which cities have active customers?", asked_at: "2026-12-12T09:30:00+00:00",
  state: "answered", status: "Answered", support: "High", clarified: null, rating: "correct",
  rating_label: "Marked correct", dataset_fingerprint: "sha256:aaa",
};
const CLARIFIED: HistoryRow = {
  ...ANSWERED, question_id: "q2", question: "Revenue by area in 2025", support: "Medium",
  clarified: "total amount · per city · 2025", rating: null, rating_label: "Not rated",
};
const FAILED: HistoryRow = {
  ...ANSWERED, question_id: "q3", question: "Which regions?", state: "failed", status: "No answer",
  support: null, rating: null, rating_label: "Not rated",
};
const WAITING: HistoryRow = { ...FAILED, question_id: "q4", question: "Top cities", state: "clarify", status: "Waiting for a choice" };

const DONE: QuestionStatus = {
  question_id: "q1", state: "done", stage: "running",
  answer: {
    status: "answered", headline: "Northvale has the most active customers", summary: "Active customers by city.",
    message: null, how_i_read: ["Count of active customers"], plan_steps: ["Count customers"], columns: ["city", "n"],
    rows: [["Northvale", 4]], row_count: 1, truncated: false, follow_ups: [],
  },
};
const FAILURE = {
  question_id: "q3", state: "failed", stage: "checking", attempt: 3, max_attempts: 3,
  attempts: [{ attempt: 1, stage: "checking", reason: "plan_rejected", ran_query: false }], queries_run: 0,
  failure: { reason: "plan_rejected", message: "The plan for your question did not pass the checks, so nothing was run on your data.",
             tried: ["understanding", "planning", "checking"], rephrasing: null },
} as unknown as QuestionStatus;

afterEach(() => vi.unstubAllGlobals());

function routes(extra: Record<string, { body: unknown; status?: number }> = {}) {
  return mockApi({
    "GET /datasets/active": { body: { dataset: SAMPLE } },
    "GET /semantic/terms": { body: { semantic_layer: SAMPLE_TERMS } },
    "GET /history": { body: { questions: [ANSWERED, CLARIFIED, FAILED, WAITING] } },
    ...extra,
  });
}

async function openHistory() {
  render(<App />);
  await screen.findByRole("heading", { name: "Data overview" });
  fireEvent.click(within(screen.getByRole("navigation", { name: "Main" })).getByRole("button", { name: "History" }));
  await screen.findByText("Which cities have active customers?");
}

describe("Screen 9: History (US-08)", () => {
  it("lists saved questions with status, support, clarification and rating", async () => {
    routes();
    await openHistory();
    expect(screen.getByRole("heading", { name: "History" })).toBeInTheDocument();
    expect(screen.getByText(/Saved on this computer\./)).toBeInTheDocument();
    const first = screen.getByRole("button", { name: /Which cities have active customers\?/ });
    expect(first).toHaveTextContent("Answered");
    expect(first).toHaveTextContent("Support: High");
    expect(first).toHaveTextContent("Marked correct");
    expect(first).toHaveTextContent("q1");
    const second = screen.getByRole("button", { name: /Revenue by area/ });
    expect(second).toHaveTextContent("Clarified: total amount · per city · 2025");
    expect(second).toHaveTextContent("Not rated");
    expect(screen.getByRole("button", { name: /Which regions\?/ })).toHaveTextContent("No answer");
  });

  it("has no clear-history button (POLICY D-4)", async () => {
    routes();
    await openHistory();
    expect(screen.queryByRole("button", { name: /clear|delete|remove/i })).toBeNull();
  });

  it("reopens an answer as recorded, with its evidence, without asking or running anything", async () => {
    const fetchSpy = routes({
      "GET /history/q1": { body: { record: ANSWERED, status: DONE } },
      "GET /questions/q1/evidence": { body: { question_id: "q1", evidence: null } },
    });
    await openHistory();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: /Which cities have active customers\?/ })));
    expect(await screen.findByText("Northvale has the most active customers")).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Answer" })).toBeInTheDocument();
    const methods = fetchSpy.mock.calls.map(([, init]) => (init?.method ?? "GET").toUpperCase());
    expect(methods.every((m) => m === "GET")).toBe(true); // nothing asked again (POLICY P-7)
  });

  it("reopens a failed question on the No answer screen", async () => {
    routes({
      "GET /history/q3": { body: { record: FAILED, status: FAILURE } },
      "GET /questions/q3/evidence": { body: { question_id: "q3", evidence: null } },
    });
    await openHistory();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: /Which regions\?/ })));
    expect(await screen.findByRole("heading", { name: "No answer" })).toBeInTheDocument();
  });

  it("a question left waiting for a choice stays on History with a note", async () => {
    routes({ "GET /history/q4": { body: { record: WAITING, status: null } } });
    await openHistory();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: /Top cities/ })));
    expect(screen.getByRole("status")).toHaveTextContent("waiting for you to choose a meaning");
    expect(screen.getByRole("heading", { name: "History" })).toBeInTheDocument();
  });
});

describe("Accessibility scan (Issue #43, RC-14)", () => {
  it("Data overview, History and a reopened answer, with the sidebar, pass the WCAG 2.1 A/AA scan and the keyboard check", async () => {
    routes({
      "GET /history/q1": { body: { record: ANSWERED, status: DONE } },
      "GET /questions/q1/evidence": { body: { question_id: "q1", evidence: null } },
    });
    render(<App />);
    await screen.findByRole("heading", { name: "Data overview" });
    await expectAccessible();
    fireEvent.click(within(screen.getByRole("navigation", { name: "Main" })).getByRole("button", { name: "History" }));
    await screen.findByText("Which cities have active customers?");
    await expectAccessible();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: /Which cities have active customers\?/ })));
    await screen.findByText("Northvale has the most active customers");
    await expectAccessible();
  });
});
