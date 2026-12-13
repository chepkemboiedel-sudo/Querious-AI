// Issue #27: screen 4 (Clarify), prototype flow B. Component tests against a mocked API.
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import type { Alternative, QuestionStatus } from "./api";
import AnswerScreen, { chosenMeaningText } from "./components/AnswerScreen";
import ClarifyScreen from "./components/ClarifyScreen";
import { SAMPLE, SAMPLE_TERMS, mockApi } from "./test-helpers";
import { expectAccessible } from "./a11y";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const ALTERNATIVES: Alternative[] = [
  {
    id: 1,
    measure: "The total of amount (orders)",
    grouping: "city (customers)",
    time_period: "order_date (orders) is between '2025-01-01' and '2025-12-31'",
  },
  {
    id: 2,
    measure: "The total of amount (orders)",
    grouping: "segment (customers)",
    time_period: "order_date (orders) is between '2025-01-01' and '2025-12-31'",
  },
];

const CLARIFY: QuestionStatus = {
  question_id: "q1",
  state: "clarify",
  stage: "understanding",
  alternatives: ALTERNATIVES,
};

const MEANING = { measure: ALTERNATIVES[1].measure, grouping: ALTERNATIVES[1].grouping, time_period: ALTERNATIVES[1].time_period };

const DONE: QuestionStatus = {
  question_id: "q1",
  state: "done",
  stage: "running",
  answer: {
    status: "answered", headline: "Highest total: Small business", summary: "Total amount by segment.", message: null,
    how_i_read: ["Calculates the total of amount (orders), shown as 'total amount'."],
    plan_steps: ["Start from the orders table."], columns: ["segment", "total amount"],
    rows: [["Small business", 10]], row_count: 1, truncated: false, chosen_meaning: MEANING,
  },
};

function renderClarify(overrides: Partial<Parameters<typeof ClarifyScreen>[0]> = {}) {
  const props = {
    question: "What was total revenue by region in 2025?",
    alternatives: ALTERNATIVES,
    onContinue: vi.fn(),
    onRephrase: vi.fn(),
    ...overrides,
  };
  render(<ClarifyScreen {...props} />);
  return props;
}

const continueButton = () => screen.getByRole("button", { name: "Continue with this meaning" });

describe("Screen 4: Clarify", () => {
  it("shows each meaning as a radio button that states its definition, none preselected", () => {
    renderClarify();
    const group = screen.getByRole("group", { name: "Which meaning do you want?" });
    const radios = within(group).getAllByRole("radio");
    expect(radios).toHaveLength(2);
    expect(radios.every((r) => !(r as HTMLInputElement).checked)).toBe(true);
    // Each option states its measure, grouping and time period, as the backend's templates wrote them.
    expect(screen.getByRole("radio", { name: /The total of amount \(orders\)/, description: /Grouped by city \(customers\)\. Time period: order_date/ })).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: /amount/, description: /Grouped by segment \(customers\)/ })).toBeInTheDocument();
  });

  it("keeps Continue disabled until a meaning is chosen", () => {
    const props = renderClarify();
    expect(continueButton()).toBeDisabled();
    fireEvent.click(continueButton());
    expect(props.onContinue).not.toHaveBeenCalled();
    fireEvent.click(screen.getAllByRole("radio")[1]);
    expect(continueButton()).toBeEnabled();
    fireEvent.click(continueButton());
    expect(props.onContinue).toHaveBeenCalledWith(2);
  });

  it('shows the note "No query has been run yet"', () => {
    renderClarify();
    expect(screen.getByText(/No query has been run yet/)).toBeInTheDocument();
  });

  it("offers None of these, rephrase", () => {
    const props = renderClarify();
    fireEvent.click(screen.getByRole("button", { name: "None of these, rephrase" }));
    expect(props.onRephrase).toHaveBeenCalledOnce();
    expect(props.onContinue).not.toHaveBeenCalled();
  });

  it("uses native, labelled controls, so the keyboard path works", () => {
    const props = renderClarify();
    const controls = [...screen.getAllByRole("radio"), continueButton(), screen.getByRole("button", { name: "None of these, rephrase" })];
    for (const control of controls) {
      expect(["INPUT", "BUTTON"]).toContain(control.tagName);
      expect(control).not.toHaveAttribute("tabindex", "-1");
      expect(control).toHaveAccessibleName();
    }
    // Focus a radio and select it as Space does, then submit the form as Enter does.
    const second = screen.getAllByRole("radio")[1];
    second.focus();
    expect(second).toHaveFocus();
    fireEvent.click(second);
    expect(second).toBeChecked();
    fireEvent.submit(second.closest("form")!);
    expect(props.onContinue).toHaveBeenCalledWith(2);
  });
});

describe("Screen 6 shows the chosen meaning", () => {
  it('lists it first under "How I read your question"', () => {
    if (DONE.state !== "done") throw new Error("fixture");
    render(<AnswerScreen question="q" answer={DONE.answer} onRephrase={() => {}} />);
    const items = screen.getByRole("heading", { name: "How I read your question" }).parentElement!.querySelectorAll("li");
    expect(items[0]).toHaveTextContent(chosenMeaningText(MEANING));
    expect(items[0]).toHaveTextContent("Meaning selected by you: The total of amount (orders); grouped by segment (customers)");
  });

  it("shows no chosen meaning when there was no choice", () => {
    if (DONE.state !== "done") throw new Error("fixture");
    render(<AnswerScreen question="q" answer={{ ...DONE.answer, chosen_meaning: null }} onRephrase={() => {}} />);
    expect(screen.queryByText(/Meaning selected by you/)).not.toBeInTheDocument();
  });
});

describe("Ask → Clarify → Working → Answer (flow B)", () => {
  async function askAmbiguous(selectionReply: () => Promise<Response>, replies: QuestionStatus[]) {
    vi.useFakeTimers();
    const api = mockApi({
      "GET /datasets/active": { body: { dataset: SAMPLE } },
      "GET /semantic/terms": { body: { semantic_layer: SAMPLE_TERMS } },
      "POST /questions": { status: 202, body: { question_id: "q1" } },
      "GET /questions/q1": async () => new Response(JSON.stringify(replies.shift()), { status: 200 }),
      "POST /questions/q1/selection": selectionReply,
    });
    render(<App />);
    await act(() => vi.advanceTimersByTimeAsync(0));
    fireEvent.click(screen.getByRole("button", { name: "Ask" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Ask your data" }), {
      target: { value: "What was total revenue by region in 2025?" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Ask question/ }));
    await act(() => vi.advanceTimersByTimeAsync(0));
    return api;
  }

  const accepted = async () => new Response(JSON.stringify({ question_id: "q1" }), { status: 202 });

  it("moves to Clarify, sends the choice, then polls to the answer that shows it", async () => {
    const api = await askAmbiguous(accepted, [CLARIFY, { question_id: "q1", state: "working", stage: "planning" }, DONE]);
    expect(screen.getByRole("heading", { name: "Choose a meaning" })).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole("radio")[1]);
    fireEvent.click(continueButton());
    await act(() => vi.advanceTimersByTimeAsync(0));
    const selection = api.mock.calls.find(([url, init]) => String(url).endsWith("/selection") && init?.method === "POST");
    expect(JSON.parse(String(selection![1]!.body))).toEqual({ alternative_id: 2 });
    expect(screen.getByRole("heading", { name: "Working" })).toBeInTheDocument();
    await act(() => vi.advanceTimersByTimeAsync(500));
    expect(screen.getByText(/Meaning selected by you/)).toBeInTheDocument();
  });

  it("None of these, rephrase sends no choice, runs nothing and returns to Ask with the question", async () => {
    const api = await askAmbiguous(accepted, [CLARIFY]);
    fireEvent.click(screen.getByRole("button", { name: "None of these, rephrase" }));
    await act(() => vi.advanceTimersByTimeAsync(0));
    const selection = api.mock.calls.find(([url]) => String(url).endsWith("/selection"));
    expect(JSON.parse(String(selection![1]!.body))).toEqual({ alternative_id: null });
    expect(screen.getByRole("textbox", { name: "Ask your data" })).toHaveValue("What was total revenue by region in 2025?");
    // No further polling: nothing else was asked of the server.
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(api.mock.calls.filter(([url]) => String(url) === "/questions/q1")).toHaveLength(1);
  });

  it("shows a problem sending the choice and stays on Clarify", async () => {
    await askAmbiguous(
      async () => new Response(JSON.stringify({ detail: { reason: "not_waiting", message: "This question is not waiting for a choice." } }), { status: 409 }),
      [CLARIFY],
    );
    fireEvent.click(screen.getAllByRole("radio")[0]);
    fireEvent.click(continueButton());
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(screen.getByRole("heading", { name: "Choose a meaning" })).toBeInTheDocument();
    expect(screen.getByRole("alert")).toBeInTheDocument();
  });
});

describe("Accessibility scan (Issue #43, RC-14)", () => {
  it("Clarify passes the WCAG 2.1 A/AA scan and the keyboard check", async () => {
    renderClarify();
    await expectAccessible();
    fireEvent.click(screen.getAllByRole("radio")[0]);
    await expectAccessible();
  });
});
