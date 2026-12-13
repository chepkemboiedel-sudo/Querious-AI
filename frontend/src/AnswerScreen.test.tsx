// Issue #25: screen 6 (Answer). Component tests against a mocked API.
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import type { Answer, QuestionStatus } from "./api";
import { chartFor } from "./chart";
import AnswerScreen from "./components/AnswerScreen";
import { SAMPLE, SAMPLE_TERMS, mockApi } from "./test-helpers";
import { expectAccessible } from "./a11y";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const BY_SEGMENT: Answer = {
  status: "answered",
  headline: "Highest total revenue: Consumer (1,200.5)",
  summary: "total revenue by segment: the highest is Consumer (1,200.5) and the lowest is Corporate (300).",
  message: null,
  how_i_read: ["Total revenue: the sum of amount over completed orders", "Grouped by segment"],
  plan_steps: ["Add up amount"],
  columns: ["segment", "total revenue"],
  rows: [["Consumer", 1200.5], ["Corporate", 300]],
  row_count: 2,
  truncated: false,
};

const BY_MONTH: Answer = {
  ...BY_SEGMENT,
  columns: ["month", "total revenue"],
  rows: [["2026-01-01", 10], ["2026-02-01", 20], ["2026-03-01", 15]],
  row_count: 3,
};

const SINGLE: Answer = {
  ...BY_SEGMENT,
  headline: "total revenue: 1,500.5",
  summary: "For the orders rows that match your question, total revenue is 1,500.5.",
  how_i_read: ["Total revenue"],
  columns: ["total revenue"],
  rows: [[1500.5]],
  row_count: 1,
};

const EMPTY: Answer = {
  status: "empty",
  headline: null,
  summary: null,
  message: "No rows matched your question, so there is no number to show.",
  how_i_read: ["Orders with status no such status"],
  plan_steps: [],
  columns: ["total revenue"],
  rows: [],
  row_count: 0,
  truncated: false,
};

function show(answer: Answer, onRephrase = () => {}) {
  return render(<AnswerScreen question="Total revenue by segment?" answer={answer} onRephrase={onRephrase} />);
}

describe("Screen 6: Answer", () => {
  it("shows the headline, the summary, a bar chart and its table", () => {
    const { container } = show(BY_SEGMENT);
    expect(screen.getByText(BY_SEGMENT.headline!)).toBeInTheDocument();
    expect(screen.getByText(BY_SEGMENT.summary!)).toBeInTheDocument();
    expect(screen.getByRole("img", { name: /Bar chart of total revenue by segment/ })).toBeInTheDocument();
    expect(container.querySelector(".recharts-wrapper")).not.toBeNull();
    const table = screen.getByRole("table");
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent)).toEqual(["segment", "total revenue"]);
    expect(within(table).getByText("1,200.5")).toBeInTheDocument();
  });

  it("draws a line chart for months, still with its table", () => {
    show(BY_MONTH);
    expect(screen.getByRole("img", { name: /Line chart of total revenue by month/ })).toBeInTheDocument();
    expect(screen.getByRole("table")).toBeInTheDocument();
  });

  it("shows a non-chartable result as a table alone", () => {
    show(SINGLE);
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(within(screen.getByRole("table")).getByText("1,500.5")).toBeInTheDocument();
    expect(chartFor({ ...BY_SEGMENT, columns: ["a", "b", "c"], rows: [["x", "y", 1], ["z", "w", 2]] })).toBeNull();
  });

  it("an empty result shows no rows matched, no number, no chart and no table", () => {
    show(EMPTY);
    const answer = screen.getByRole("region", { name: "Answer" });
    expect(screen.getByRole("status")).toHaveTextContent("No rows matched");
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    const text = (answer.textContent ?? "").replace("Total revenue by segment?", "");
    expect(text).not.toMatch(/\d/);
  });

  it("shows How I read your question with a Rephrase action", () => {
    const onRephrase = vi.fn();
    show(BY_SEGMENT, onRephrase);
    expect(screen.getByRole("heading", { name: "How I read your question" })).toBeInTheDocument();
    expect(screen.getByText("Grouped by segment")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Not what you meant? Rephrase" }));
    expect(onRephrase).toHaveBeenCalled();
  });

  it("the table toggle is a labelled button with its state, and the table is shown by default", () => {
    show(BY_SEGMENT);
    const toggle = screen.getByRole("button", { name: /Hide the underlying table/ });
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    toggle.focus();
    expect(toggle).toHaveFocus();
    fireEvent.click(toggle);
    expect(screen.getByRole("button", { name: /View the underlying table/ })).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("shows no SQL and no raw plan", () => {
    show(BY_SEGMENT);
    expect(document.body.textContent).not.toMatch(/SELECT|FROM\s|ir_version|source_table|plan_steps/);
  });
});

describe("Working → Answer → Rephrase", () => {
  it("moves to the Answer when the run finishes, and Rephrase returns to Ask with the question", async () => {
    vi.useFakeTimers();
    const done: QuestionStatus = { question_id: "q1", state: "done", stage: "running", answer: BY_SEGMENT };
    const replies: QuestionStatus[] = [{ question_id: "q1", state: "working", stage: "running" }, done];
    mockApi({
      "GET /datasets/active": { body: { dataset: SAMPLE } },
      "GET /semantic/terms": { body: { semantic_layer: SAMPLE_TERMS } },
      "POST /questions": { status: 202, body: { question_id: "q1" } },
      "GET /questions/q1": async () => new Response(JSON.stringify(replies.shift()), { status: 200 }),
    });
    render(<App />);
    await act(() => vi.advanceTimersByTimeAsync(0));
    fireEvent.click(screen.getByRole("button", { name: "Ask" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Ask your data" }), { target: { value: "Revenue by segment?" } });
    fireEvent.click(screen.getByRole("button", { name: /Ask question/ }));
    await act(() => vi.advanceTimersByTimeAsync(500));

    expect(screen.getByRole("heading", { name: "Answer", level: 2 })).toBeInTheDocument();
    expect(screen.getByText(BY_SEGMENT.headline!)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Not what you meant? Rephrase" }));
    expect(screen.getByRole("textbox", { name: "Ask your data" })).toHaveValue("Revenue by segment?");
  });
});

describe("Accessibility scan (Issue #43, RC-14)", () => {
  it.each([["bar chart", BY_SEGMENT], ["line chart", BY_MONTH], ["single value", SINGLE], ["empty result", EMPTY]] as const)(
    "the Answer (%s) passes the WCAG 2.1 A/AA scan and the keyboard check",
    async (_, answer) => {
      show(answer);
      await expectAccessible();
    },
  );
});
