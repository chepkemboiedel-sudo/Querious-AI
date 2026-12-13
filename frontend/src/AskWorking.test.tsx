// Issue #24: screens 3 (Ask) and 5 (Working). Component tests against a mocked API.
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import type { QuestionStatus } from "./api";
import AskScreen from "./components/AskScreen";
import WorkingScreen from "./components/WorkingScreen";
import { buildSuggestions, checkAgainstSchema } from "./suggestions";
import { SAMPLE, SAMPLE_TERMS, UPLOAD, mockApi } from "./test-helpers";
import { expectAccessible } from "./a11y";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const working = (stage: QuestionStatus["stage"]): QuestionStatus =>
  ({ question_id: "q1", state: "working", stage }) as QuestionStatus;

const DONE: QuestionStatus = {
  question_id: "q1",
  state: "done",
  stage: "running",
  answer: {
    status: "answered", headline: "Highest revenue: North", summary: "Revenue by region.", message: null,
    how_i_read: ["Total revenue"], plan_steps: ["Add up revenue"], columns: ["region", "revenue"],
    rows: [["North", 10]], row_count: 1, truncated: false,
  },
};

describe("Screen 3: Ask", () => {
  it("shows the Ask your data card and the can / can't scope hint", () => {
    render(<AskScreen dataset={SAMPLE} layer={SAMPLE_TERMS} onAsk={() => {}} />);
    expect(screen.getByRole("form", { name: "Ask your data" })).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Ask your data" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Querious can" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Querious can’t" })).toBeInTheDocument();
    expect(screen.getByText(/Change or delete data, predict the future/)).toBeInTheDocument();
  });

  it("suggests template questions for the sample, using its business terms", () => {
    const questions = buildSuggestions(SAMPLE, SAMPLE_TERMS).map((s) => s.question);
    expect(questions).toEqual([
      "What is total revenue by segment?",
      "How many active customers are there in each segment?",
      "What is the average amount?",
    ]);
  });

  it("suggests template questions for an upload schema without terms", () => {
    const suggestions = buildSuggestions(UPLOAD, null);
    expect(suggestions.map((s) => s.question)).toEqual([
      "What is the total revenue by region?",
      "How many sales rows are there for each region?",
      "What is the average revenue?",
    ]);
    expect(suggestions.every((s) => s.terms.length === 0)).toBe(true);
  });

  it("checks each suggestion against the schema and terms", () => {
    const [first] = buildSuggestions(SAMPLE, SAMPLE_TERMS);
    expect(checkAgainstSchema(first, SAMPLE, SAMPLE_TERMS)).toBe(true);
    expect(checkAgainstSchema(first, SAMPLE, null)).toBe(false); // the term is not declared
    const missing = { ...first, columns: [{ table: "customers", column: "no_such_column" }] };
    expect(checkAgainstSchema(missing, SAMPLE, SAMPLE_TERMS)).toBe(false);
  });

  it("shows a note when no suggestion fits", () => {
    const bare = { ...UPLOAD, tables: [{ name: "t", row_count: 1, columns: [{ name: "id", type: "BIGINT" }] }], examples: {} };
    render(<AskScreen dataset={bare} layer={null} onAsk={() => {}} />);
    expect(screen.getByText(/No suggestions yet/)).toBeInTheDocument();
  });

  it("builds suggestions with no model call and no API call", () => {
    const spy = mockApi({});
    render(<AskScreen dataset={SAMPLE} layer={SAMPLE_TERMS} onAsk={() => {}} />);
    expect(screen.getAllByRole("button", { name: /\?/ })).toHaveLength(3);
    expect(spy).not.toHaveBeenCalled();
  });

  it("asks with Enter or a suggestion, and refuses an empty question in words", () => {
    const onAsk = vi.fn();
    render(<AskScreen dataset={SAMPLE} layer={SAMPLE_TERMS} onAsk={onAsk} />);
    const box = screen.getByRole("textbox", { name: "Ask your data" });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(screen.getByRole("alert")).toHaveTextContent("Type a question first.");
    expect(onAsk).not.toHaveBeenCalled();
    fireEvent.change(box, { target: { value: "  Total revenue?  " } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onAsk).toHaveBeenLastCalledWith("Total revenue?");
    fireEvent.click(screen.getByRole("button", { name: /What is the average amount\?/ }));
    expect(onAsk).toHaveBeenLastCalledWith("What is the average amount?");
  });
});

describe("Screen 5: Working", () => {
  it("names the four stages and marks each in words, not colour alone", () => {
    render(<WorkingScreen question="Total?" status={working("checking")} onAskAnother={() => {}} />);
    const rows = within(screen.getByRole("list")).getAllByRole("listitem");
    expect(rows.map((r) => r.textContent)).toEqual([
      "✓Understanding your questionDone",
      "✓Planning the queryDone",
      "…Checking the planIn progress",
      "Running on your data (read-only)Waiting",
    ]);
  });

  it("shows the nothing-run note until execution starts", () => {
    const { rerender } = render(<WorkingScreen question="Total?" status={working("planning")} onAskAnother={() => {}} />);
    expect(screen.getByText("Nothing has been run on your data yet.")).toBeInTheDocument();
    rerender(<WorkingScreen question="Total?" status={working("running")} onAskAnother={() => {}} />);
    expect(screen.queryByText("Nothing has been run on your data yet.")).not.toBeInTheDocument();
  });

  it("shows a failure in words at the stage it stopped", () => {
    const failed: QuestionStatus = {
      question_id: "q1", state: "failed", stage: "checking",
      failure: { reason: "plan_rejected", message: "The plan did not pass the checks.", tried: ["understanding"] },
    };
    render(<WorkingScreen question="Total?" status={failed} onAskAnother={() => {}} />);
    expect(screen.getByRole("alert")).toHaveTextContent("The plan did not pass the checks.");
    expect(screen.getByText("Problem found")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ask another question" })).toBeInTheDocument();
  });
});

describe("Ask → Working with polling (OD-6)", () => {
  it("polls about every 500 ms and shows each stage, with no SQL or plan on screen", async () => {
    vi.useFakeTimers();
    const replies = [working("understanding"), working("planning"), working("checking"), working("running"), DONE];
    const statusCalls: number[] = [];
    mockApi({
      "GET /datasets/active": { body: { dataset: SAMPLE } },
      "GET /semantic/terms": { body: { semantic_layer: SAMPLE_TERMS } },
      "POST /questions": { status: 202, body: { question_id: "q1" } },
      "GET /questions/q1": async () => {
        statusCalls.push(Date.now());
        return new Response(JSON.stringify(replies.shift()), { status: 200 });
      },
    });
    render(<App />);
    await act(() => vi.advanceTimersByTimeAsync(0));
    fireEvent.click(screen.getByRole("button", { name: "Ask" }));
    fireEvent.click(screen.getByRole("button", { name: /What is total revenue by segment\?/ }));
    await act(() => vi.advanceTimersByTimeAsync(0));

    expect(screen.getByRole("heading", { name: "Working" })).toBeInTheDocument();
    expect(screen.getByText("In progress").closest("li")).toHaveTextContent("Understanding your question");
    expect(screen.getByText("Nothing has been run on your data yet.")).toBeInTheDocument();

    await act(() => vi.advanceTimersByTimeAsync(500));
    expect(screen.getByText("In progress").closest("li")).toHaveTextContent("Planning the query");
    await act(() => vi.advanceTimersByTimeAsync(500));
    expect(screen.getByText("In progress").closest("li")).toHaveTextContent("Checking the plan");
    expect(screen.getByText("Nothing has been run on your data yet.")).toBeInTheDocument();
    await act(() => vi.advanceTimersByTimeAsync(500));
    expect(screen.getByText("In progress").closest("li")).toHaveTextContent("Running on your data");
    expect(screen.queryByText("Nothing has been run on your data yet.")).not.toBeInTheDocument();
    await act(() => vi.advanceTimersByTimeAsync(500));

    expect(statusCalls).toHaveLength(5);
    const gaps = statusCalls.slice(1).map((t, i) => t - statusCalls[i]);
    expect(gaps.every((g) => g === 500)).toBe(true);
    expect(screen.queryByText("In progress")).not.toBeInTheDocument();
    const text = document.body.textContent ?? "";
    expect(text).not.toMatch(/SELECT|FROM\s|ir_version|source_table/);
  });
});

describe("Accessibility scan (Issue #43, RC-14)", () => {
  it("Ask passes the WCAG 2.1 A/AA scan and the keyboard check, with and without an error", async () => {
    const { unmount } = render(<AskScreen dataset={SAMPLE} layer={SAMPLE_TERMS} onAsk={() => {}} />);
    await expectAccessible();
    unmount();
    render(<AskScreen dataset={SAMPLE} layer={SAMPLE_TERMS} onAsk={() => {}} error="The server could not be reached." />);
    await expectAccessible();
  });

  it("Working passes the WCAG 2.1 A/AA scan and the keyboard check at each stage", async () => {
    for (const stage of ["understanding", "planning", "checking", "running"] as const) {
      const { unmount } = render(<WorkingScreen question="Total?" status={working(stage)} onAskAnother={() => {}} />);
      await expectAccessible();
      unmount();
    }
  });
});
