// Issue #41 (TMP-32): up to three schema-validated follow-up questions on screen 6.
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import type { FollowUp, QuestionStatus } from "./api";
import FollowUps from "./components/FollowUps";
import { SAMPLE, SAMPLE_TERMS, mockApi } from "./test-helpers";
import { expectAccessible } from "./a11y";

const FOLLOW_UPS: FollowUp[] = [
  { question: "What is the total amount by status?", basis: "orders.amount · orders.status" },
  { question: "What is the total amount by month of order date?", basis: "orders.amount · orders.order_date" },
  { question: "Which 5 category values have the highest total amount?", basis: "orders.amount · orders.category" },
];

const done = (id: string, followUps: FollowUp[]): QuestionStatus => ({
  question_id: id,
  state: "done",
  stage: "running",
  answer: {
    status: "answered", headline: "Highest total: Toys", summary: "Total amount by category.", message: null,
    how_i_read: ["Total amount"], plan_steps: ["Add up amount"], columns: ["category", "total"],
    rows: [["Toys", 10]], row_count: 1, truncated: false, follow_ups: followUps,
  },
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("Screen 6: follow-up chips", () => {
  it("shows at most three labelled, keyboard-reachable chips with what each uses", () => {
    render(<FollowUps followUps={[...FOLLOW_UPS, { question: "A fourth?", basis: "x" }]} onAsk={() => {}} />);
    const group = screen.getByRole("group", { name: "Suggested follow-ups" });
    const chips = within(group).getAllByRole("button");
    expect(chips).toHaveLength(3);
    expect(chips[0]).toHaveTextContent("What is the total amount by status?");
    expect(chips[0]).toHaveTextContent("uses orders.amount · orders.status");
    chips[0].focus();
    expect(chips[0]).toHaveFocus();
    expect(screen.queryByText("A fourth?")).toBeNull();
  });

  it("shows nothing when no follow-up is valid", () => {
    const { container } = render(<FollowUps followUps={[]} onAsk={() => {}} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("asks the picked follow-up as a new question, not automatically", () => {
    const onAsk = vi.fn();
    render(<FollowUps followUps={FOLLOW_UPS} onAsk={onAsk} />);
    expect(onAsk).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /by month of order date/ }));
    expect(onAsk).toHaveBeenCalledWith("What is the total amount by month of order date?");
  });

  it("starts a new question through the whole pipeline when a chip is picked", async () => {
    vi.useFakeTimers();
    const asked: string[] = [];
    const fetchSpy = mockApi({
      "GET /datasets/active": { body: { dataset: SAMPLE } },
      "GET /semantic/terms": { body: { semantic_layer: SAMPLE_TERMS } },
      "POST /questions": async () => {
        const id = asked.length === 0 ? "q1" : "q2";
        asked.push(id);
        return new Response(JSON.stringify({ question_id: id }), { status: 202 });
      },
      "GET /questions/q1": { body: done("q1", FOLLOW_UPS) },
      "GET /questions/q2": { body: done("q2", []) },
      "GET /questions/q1/evidence": { body: { question_id: "q1", evidence: null } },
      "GET /questions/q2/evidence": { body: { question_id: "q2", evidence: null } },
    });
    render(<App />);
    await act(() => vi.advanceTimersByTimeAsync(0));
    fireEvent.click(screen.getByRole("button", { name: "Ask" }));
    fireEvent.click(screen.getByRole("button", { name: /What is total revenue by segment\?/ }));
    await act(() => vi.advanceTimersByTimeAsync(0));
    const chip = screen.getByRole("button", { name: /What is the total amount by status\?/ });
    fireEvent.click(chip);
    await act(() => vi.advanceTimersByTimeAsync(0));
    const posts = fetchSpy.mock.calls.filter(([, init]) => (init?.method ?? "GET") === "POST");
    expect(posts).toHaveLength(2);
    expect(JSON.parse(String(posts[1][1]?.body))).toEqual({ question: "What is the total amount by status?" });
    expect(asked).toEqual(["q1", "q2"]);
    // The new answer has no follow-ups, so no chips are shown for it.
    expect(screen.queryByRole("group", { name: "Suggested follow-ups" })).toBeNull();
  });
});

describe("Accessibility scan (Issue #43, RC-14)", () => {
  it("the follow-up chips pass the WCAG 2.1 A/AA scan and the keyboard check", async () => {
    render(<FollowUps followUps={FOLLOW_UPS} onAsk={() => {}} />);
    await expectAccessible();
  });
});
