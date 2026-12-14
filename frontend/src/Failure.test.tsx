// Issue #30: screen 8 (Honest failure) and the AI-service-unavailable state, prototype flow E.
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import type { QuestionStatus } from "./api";
import FailureScreen, { capabilityLine, whatITried } from "./components/FailureScreen";
import { SAMPLE, SAMPLE_TERMS, mockApi } from "./test-helpers";
import { expectAccessible } from "./a11y";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

type Failed = Extract<QuestionStatus, { state: "failed" }>;

function failed(reason: string, message: string, extra: Partial<Failed> = {}, rephrasing: string | null = null): Failed {
  return {
    question_id: "q1",
    state: "failed",
    stage: "understanding",
    attempt: null,
    max_attempts: 3,
    attempts: [],
    queries_run: 0,
    failure: { reason, message, tried: ["understanding"], rephrasing },
    ...extra,
  };
}

const REPHRASE = "What is the total amount in orders by category?";
const NOT_RUN = (n: number, reason = "plan_rejected") => ({ attempt: n, stage: "checking" as const, reason, ran_query: false });

const CASES: Record<string, Failed> = {
  forecast: failed("forecast", "Querious answers questions about data that already exists. It does not forecast or predict future values, so nothing was run.", {}, "What was the total amount in orders over the last year?"),
  data_change: failed("data_change", "Querious only reads your data and never changes it, so nothing was run.", {}, REPHRASE),
  causal: failed("causal", "Querious can show what your data contains, but not why it happened, so nothing was run.", {}, REPHRASE),
  unsupported: failed("unsupported", "This is not something Querious can do with your data, so nothing was run.", {}, REPHRASE),
  unsupported_aggregate: failed(
    "unsupported_aggregate",
    "Querious can't compute medians, percentiles, modes, standard deviations or variances yet. It can compute totals, averages, minimums, maximums and counts, so nothing was run.",
    {},
    "What is the average amount in orders?",
  ),
  missing_data: failed(
    "missing_data",
    "Your dataset does not have the data this question asks about, so nothing was run on your data.",
    { stage: "checking", attempt: 3, attempts: [NOT_RUN(1), NOT_RUN(2), NOT_RUN(3)] },
    REPHRASE,
  ),
  checks: failed(
    "plan_rejected",
    "The plan for your question did not pass the checks, so there is no answer to show.",
    {
      stage: "checking",
      attempt: 3,
      queries_run: 1,
      attempts: [{ attempt: 1, stage: "running", reason: "checks", ran_query: true }, NOT_RUN(2), NOT_RUN(3)],
    },
    REPHRASE,
  ),
  service_unavailable: failed("service_unavailable", "The AI planning service is not available right now, so nothing was run on your data. Try again in a moment."),
  service_rate_limited: failed("service_rate_limited", "The AI planning service is busy and refused more requests for now, so nothing was run on your data. Wait a minute, then try again."),
  service_not_configured: failed("service_not_configured", "The AI planning service is not set up on this computer (its API key or model name is missing), so nothing was run."),
};
const SERVICE = ["service_unavailable", "service_rate_limited", "service_not_configured"];

function renderFailure(status: Failed) {
  const props = { onRephrase: vi.fn(), onTryAgain: vi.fn(), onAsk: vi.fn(), onSeeData: vi.fn() };
  const view = render(<FailureScreen question="What will sales be next quarter?" status={status} {...props} />);
  return { ...props, view };
}

/** Screen text outside "What I tried" and the attempt list: the only places with attempt counts. */
function textOutsideTheRunDescription(container: HTMLElement): string {
  const copy = container.cloneNode(true) as HTMLElement;
  copy.querySelectorAll("[data-testid='what-i-tried'], ol[aria-label='Attempts']").forEach((n) => n.remove());
  return copy.textContent ?? "";
}

describe("Screen 8: Honest failure", () => {
  it.each(Object.entries(CASES))("%s: shows the reason, what was tried and no number", (_, status) => {
    const { view } = renderFailure(status);
    const alert = screen.getByRole("alert");
    expect(within(alert).getByText("No answer")).toBeInTheDocument(); // status in words (E-2)
    expect(within(alert).getByText(status.failure.message)).toBeInTheDocument();
    expect(screen.getByText(/No numbers are shown/)).toBeInTheDocument();
    expect(screen.getByText("Capability check:")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "What I tried" })).toBeInTheDocument();
    expect(screen.getByTestId("what-i-tried")).toHaveTextContent(/planning attempt|no query was run/);
    // No answer and no score: no table, no support level, no digits outside the run description.
    expect(view.container.querySelector("table")).toBeNull();
    expect(view.container.textContent).not.toMatch(/\b(High|Medium|Low)\b/);
    expect(textOutsideTheRunDescription(view.container)).not.toMatch(/\d/);
  });

  it.each(["forecast", "data_change", "causal", "unsupported", "missing_data", "checks"])(
    "%s: offers its schema-valid suggestion, which asks it",
    (key) => {
      const status = CASES[key];
      const { onAsk } = renderFailure(status);
      const group = screen.getByRole("group", { name: "Questions I can answer" });
      fireEvent.click(within(group).getByRole("button", { name: `${status.failure.rephrasing} →` }));
      expect(onAsk).toHaveBeenCalledWith(status.failure.rephrasing);
    },
  );

  it("shows the capability line for each kind", () => {
    renderFailure(CASES.forecast);
    expect(screen.getByText("Forecasting future values: not supported.")).toBeInTheDocument();
  });

  it("says which summaries are not supported for a median or similar question (#90)", () => {
    renderFailure(CASES.unsupported_aggregate);
    expect(
      screen.getByText(
        "Medians, percentiles, modes and spreads: not supported yet (totals, averages, minimums, maximums and counts are).",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/What is the average amount in orders\?/)).toBeInTheDocument();
  });

  it("lists each attempt with its outcome in words", () => {
    renderFailure(CASES.checks);
    const items = within(screen.getByRole("list", { name: "Attempts" })).getAllByRole("listitem");
    expect(items.map((i) => i.querySelector(".attempt-head")?.textContent)).toEqual([
      "Attempt 1 · Ran a query, failed its checks",
      "Attempt 2 · Not executed",
      "Attempt 3 · Not executed",
    ]);
  });

  it("says how many attempts ran a query, and never that nothing was run after one did", () => {
    const { view } = renderFailure(CASES.checks);
    expect(screen.getByTestId("what-i-tried")).toHaveTextContent("3 planning attempts. 1 of them ran a query on your data.");
    expect(view.container.textContent).not.toMatch(/nothing was run/i);
  });

  it("says when no attempt ran a query", () => {
    expect(whatITried(CASES.missing_data)).toBe("3 planning attempts. None of them ran a query on your data.");
    expect(whatITried(CASES.forecast)).toMatch(/^Stopped at the capability check/);
    expect(whatITried({ ...CASES.missing_data, attempts: [NOT_RUN(1)], queries_run: 0 })).toBe(
      "1 planning attempt. It did not run a query on your data.",
    );
  });

  it("Rephrase and See what's in the data are reachable buttons", () => {
    const { onRephrase, onSeeData } = renderFailure(CASES.causal);
    const rephrase = screen.getByRole("button", { name: "Rephrase" });
    rephrase.focus();
    expect(rephrase).toHaveFocus(); // a native button: keyboard-reachable
    fireEvent.click(rephrase);
    fireEvent.click(screen.getByRole("button", { name: "See what’s in the data" }));
    expect(onRephrase).toHaveBeenCalled();
    expect(onSeeData).toHaveBeenCalled();
  });
});

describe("The capability line after an earlier attempt ran a query (#29 review, findings 1 and 5)", () => {
  const RAN = { attempt: 1, stage: "running" as const, reason: "checks", ran_query: true };

  it("an AI-service failure on a later attempt does not say Not reached", () => {
    const status = failed(
      "service_unavailable",
      "The AI planning service stopped answering, so there is no answer to show. Try again in a moment.",
      {
        stage: "planning",
        attempt: 2,
        queries_run: 1,
        attempts: [RAN, { attempt: 2, stage: "planning", reason: "service_unavailable", ran_query: false }],
      },
    );
    const { view } = renderFailure(status);
    expect(screen.getByText(/an earlier attempt ran a query, then the AI service stopped answering/)).toBeInTheDocument();
    expect(view.container.textContent).not.toMatch(/Not reached/);
    expect(screen.getByTestId("what-i-tried")).toHaveTextContent("2 planning attempts. 1 of them ran a query on your data.");
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  it("a plan rejected after an earlier attempt ran does not say the question could not be matched", () => {
    const { view } = renderFailure(CASES.checks);
    expect(screen.getByText("Supported operation: an earlier attempt ran a query, but no later plan passed its checks.")).toBeInTheDocument();
    expect(view.container.textContent).not.toMatch(/Could not match the question/);
  });

  it.each(["plan_invalid", "plan_rejected", "compile"])("%s after a query uses the after-a-query wording", (reason) => {
    const status = failed(reason, "…so there is no answer to show.", { queries_run: 1, attempts: [RAN] });
    expect(capabilityLine(status)).toMatch(/^Supported operation: an earlier attempt ran a query/);
  });

  it("keeps the original lines when no attempt ran a query", () => {
    expect(capabilityLine(CASES.service_unavailable)).toBe("Not reached: the AI service did not answer.");
    expect(capabilityLine({ ...CASES.missing_data, failure: { ...CASES.missing_data.failure, reason: "plan_rejected" } })).toBe(
      "Could not match the question to supported operations on this data.",
    );
  });
});

describe("The AI-service-unavailable state", () => {
  it.each(SERVICE)("%s: a clear message with Try again, no suggestions and no partial answer", (key) => {
    const { onTryAgain, view } = renderFailure(CASES[key]);
    expect(screen.getByRole("heading", { level: 2, name: /The AI service/ })).toBeInTheDocument();
    expect(screen.getByText("Not reached: the AI service did not answer.")).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Questions I can answer" })).toBeNull();
    expect(view.container.querySelector("table")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(onTryAgain).toHaveBeenCalled();
  });

  it("is not offered for a failure about the question", () => {
    renderFailure(CASES.forecast);
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });
});

describe("Screen 8 in the app", () => {
  const QUESTION = "What will sales be next quarter?";

  async function askAndFail(statuses: QuestionStatus[]) {
    vi.useFakeTimers();
    const replies = [...statuses];
    const api = mockApi({
      "GET /datasets/active": { body: { dataset: SAMPLE } },
      "GET /semantic/terms": { body: { semantic_layer: SAMPLE_TERMS } },
      "POST /questions": { status: 202, body: { question_id: "q1" } },
      "GET /questions/q1": async () => new Response(JSON.stringify(replies.shift()), { status: 200 }),
    });
    render(<App />);
    await act(() => vi.advanceTimersByTimeAsync(0));
    fireEvent.click(screen.getByRole("button", { name: "Ask" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Ask your data" }), { target: { value: QUESTION } });
    fireEvent.click(screen.getByRole("button", { name: /Ask question/ }));
    await act(() => vi.advanceTimersByTimeAsync(0));
    return api;
  }

  it("moves a failed run to screen 8, and Rephrase returns to Ask with the question", async () => {
    await askAndFail([CASES.forecast]);
    expect(screen.getByRole("heading", { level: 1, name: "No answer" })).toBeInTheDocument();
    expect(screen.getByText(CASES.forecast.failure.message)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Rephrase" }));
    expect(screen.getByRole("textbox", { name: "Ask your data" })).toHaveValue(QUESTION);
  });

  it("Try again asks the same question again", async () => {
    const done: QuestionStatus = {
      question_id: "q1", state: "done", stage: "running",
      answer: {
        status: "empty", headline: null, summary: null, message: "No rows matched.", how_i_read: [], plan_steps: [],
        columns: [], rows: [], row_count: 0, truncated: false,
      },
    };
    const api = await askAndFail([CASES.service_unavailable, done]);
    expect(screen.getByRole("heading", { level: 2, name: "The AI service isn’t responding" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await act(() => vi.advanceTimersByTimeAsync(0));
    const asks = api.mock.calls.filter(([url, init]) => String(url) === "/questions" && init?.method === "POST");
    expect(asks).toHaveLength(2);
    expect(JSON.parse(String(asks[1][1]!.body))).toEqual({ question: QUESTION });
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });
});

describe("A required check that could not run (Issue #32)", () => {
  it("says so in words: title, capability line and the attempt", () => {
    const status = failed("checks_unavailable", "A required check could not run, so there is no answer to show.", {
      stage: "running",
      attempt: 1,
      queries_run: 1,
      attempts: [{ attempt: 1, stage: "running", reason: "checks_unavailable", ran_query: true }],
    });
    expect(capabilityLine(status)).toBe("Supported operation, but a required check of the result could not run.");
    const { view } = renderFailure(status);
    expect(screen.getByText("Attempt 1 · Ran a query, a required check could not run")).toBeInTheDocument();
    expect(screen.getByText("The query ran, but a required check of its result could not run.")).toBeInTheDocument();
    expect(view.container.querySelector("table")).toBeNull();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });
});

describe("Provenance that could not be recorded (Issue #35)", () => {
  it("says so in words: capability line and the attempt, and shows no table", () => {
    const status = failed(
      "provenance_incomplete",
      "Querious could not record which data the answer used, so there is no answer to show.",
      {
        stage: "running",
        attempt: 1,
        queries_run: 1,
        attempts: [{ attempt: 1, stage: "running", reason: "provenance_incomplete", ran_query: true }],
      },
    );
    expect(capabilityLine(status)).toBe("Supported operation, but the data the answer used could not be recorded.");
    const { view } = renderFailure(status);
    expect(screen.getByText("Attempt 1 · Ran a query, the data used could not be recorded")).toBeInTheDocument();
    expect(screen.getByText("The query ran, but the data it used could not be recorded.")).toBeInTheDocument();
    expect(view.container.querySelector("table")).toBeNull();
  });
});

describe("Accessibility scan (Issue #43, RC-14)", () => {
  it.each(Object.keys(CASES))("No answer (%s) passes the WCAG 2.1 A/AA scan and the keyboard check", async (kind) => {
    mockApi({});
    renderFailure(CASES[kind]);
    await expectAccessible();
  });
});
