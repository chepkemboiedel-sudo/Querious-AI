// Issue #40 (TMP-31): the Correct / Flag an issue buttons on the answer (screen 10).
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import type { HistoryRow, QuestionStatus } from "./api";
import AnswerFeedback from "./components/AnswerFeedback";
import { SAMPLE, SAMPLE_TERMS, mockApi } from "./test-helpers";
import { expectAccessible } from "./a11y";

afterEach(() => vi.unstubAllGlobals());

const ok = (rating: string) => ({ body: { question_id: "q1", rating } });

describe("Screen 10: answer feedback (US-09)", () => {
  it("labels the buttons Correct and Flag an issue and stores correct or incorrect", async () => {
    const fetchSpy = mockApi({ "POST /questions/q1/feedback": ok("correct") });
    render(<AnswerFeedback questionId="q1" />);
    const group = screen.getByRole("group", { name: "Rate this answer" });
    const correct = within(group).getByRole("button", { name: "Correct" });
    const flag = within(group).getByRole("button", { name: "Flag an issue" });
    expect(correct).toHaveAttribute("aria-pressed", "false");
    await act(async () => fireEvent.click(correct));
    expect(JSON.parse(String(fetchSpy.mock.calls[0][1]?.body))).toEqual({ rating: "correct" });
    expect(correct).toHaveAttribute("aria-pressed", "true");
    expect(flag).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByRole("status")).toHaveTextContent("Marked correct · saved with q1"); // in words, not colour

    mockApi({ "POST /questions/q1/feedback": ok("incorrect") });
    await act(async () => fireEvent.click(flag));
    expect(flag).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("status")).toHaveTextContent("Issue flagged · saved with q1");
  });

  it("the buttons are keyboard-reachable native buttons", () => {
    mockApi({});
    render(<AnswerFeedback questionId="q1" />);
    for (const name of ["Correct", "Flag an issue"]) {
      const button = screen.getByRole("button", { name });
      expect(button.tagName).toBe("BUTTON");
      button.focus();
      expect(button).toHaveFocus();
    }
  });

  it("shows the recorded rating when reopened", () => {
    mockApi({});
    render(<AnswerFeedback questionId="q1" initial="incorrect" />);
    expect(screen.getByRole("button", { name: "Flag an issue" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("status")).toHaveTextContent("Issue flagged");
  });

  it("says so when the rating could not be saved", async () => {
    mockApi({ "POST /questions/q1/feedback": { status: 409, body: { detail: { reason: "not_answered", message: "Only a released answer can be rated." } } } });
    render(<AnswerFeedback questionId="q1" />);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Correct" })));
    expect(screen.getByRole("alert")).toHaveTextContent("Only a released answer can be rated.");
    expect(screen.getByRole("button", { name: "Correct" })).toHaveAttribute("aria-pressed", "false");
  });

  it("a reopened answer shows its rating, and rating it changes nothing else on screen", async () => {
    const row: HistoryRow = {
      question_id: "q1", question: "Which cities have active customers?", asked_at: "2026-12-12T09:30:00+00:00",
      state: "answered", status: "Answered", support: "High", clarified: null, rating: "correct",
      rating_label: "Marked correct", dataset_fingerprint: "sha256:aaa",
    };
    const done: QuestionStatus = {
      question_id: "q1", state: "done", stage: "running",
      answer: { status: "answered", headline: "Northvale has the most active customers", summary: null, message: null,
                how_i_read: ["Count of active customers"], plan_steps: [], columns: ["city", "n"], rows: [["Northvale", 4]],
                row_count: 1, truncated: false, follow_ups: [] },
    };
    mockApi({
      "GET /datasets/active": { body: { dataset: SAMPLE } },
      "GET /semantic/terms": { body: { semantic_layer: SAMPLE_TERMS } },
      "GET /history": { body: { questions: [row] } },
      "GET /history/q1": { body: { record: row, status: done } },
      "GET /questions/q1/evidence": { body: { question_id: "q1", evidence: null } },
      "POST /questions/q1/feedback": ok("incorrect"),
    });
    render(<App />);
    await screen.findByRole("heading", { name: "Data overview" });
    fireEvent.click(within(screen.getByRole("navigation", { name: "Main" })).getByRole("button", { name: "History" }));
    const saved = await screen.findByRole("button", { name: /Which cities/ });
    await act(async () => fireEvent.click(saved));
    expect(await screen.findByRole("button", { name: "Correct" })).toHaveAttribute("aria-pressed", "true");
    const before = screen.getByRole("region", { name: "Answer" }).querySelector(".answer-table")?.textContent;
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Flag an issue" })));
    expect(screen.getByRole("button", { name: "Flag an issue" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("Northvale has the most active customers")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Answer" }).querySelector(".answer-table")?.textContent).toBe(before);
  });
});

describe("Accessibility scan (Issue #43, RC-14)", () => {
  it("the feedback buttons pass the WCAG 2.1 A/AA scan and the keyboard check, before and after rating", async () => {
    mockApi({ "POST /questions/q1/feedback": ok("correct") });
    render(<AnswerFeedback questionId="q1" />);
    await expectAccessible();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Correct" })));
    await screen.findByText(/Marked correct/);
    await expectAccessible();
  });
});
