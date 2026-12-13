// Issue #38 (TMP-29): the correction replay inside the Verification support card.
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Replay } from "./api";
import ReplayPanel from "./components/ReplayPanel";
import { mockApi } from "./test-helpers";
import { expectAccessible } from "./a11y";

const REPLAY: Replay = {
  total: 2,
  note: "Replay reads recorded audit events; it does not call the AI or rerun the query.",
  outcome: { state: "answered", text: "Answer released" },
  attempts: [
    {
      attempt: 1, stage: "checking", stage_label: "Validation", label: "not_executed", outcome: "Not executed",
      reason: "The plan for your question did not pass the checks, so nothing was run on your data.",
      error: "group_by.0.column: the table 'customers' has no column named 'region'", failed_checks: [],
      plan_change: [], sql: null,
    },
    {
      attempt: 2, stage: "running", stage_label: "Execution and checks", label: "answer_released",
      outcome: "Answer released",
      reason: "The plan passed validation, was compiled, ran read-only and passed its required checks.",
      error: null, failed_checks: [], plan_change: ['group by: ["customers.region"] → ["customers.city"]'],
      sql: 'SELECT "customers"."city" FROM "customers"',
    },
  ],
};

const CHECKS_FAILED: Replay = {
  ...REPLAY,
  attempts: [{ ...REPLAY.attempts[1], attempt: 1, label: "executed_failed_checks", outcome: "Executed but failed checks",
    reason: "The result did not pass its checks, so there is no answer to show.", error: "Failed result checks: row_multiplication",
    failed_checks: ["row_multiplication"], plan_change: [] }],
  total: 1,
};

afterEach(() => vi.unstubAllGlobals());

async function openReplay(replay: Replay) {
  const fetchSpy = mockApi({ "GET /questions/q1/replay": { body: { question_id: "q1", replay } } });
  render(<ReplayPanel questionId="q1" />);
  const toggle = screen.getByRole("button", { name: /Replay correction/ });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(fetchSpy).not.toHaveBeenCalled(); // nothing is read until the user opens it
  await act(async () => fireEvent.click(toggle));
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  return fetchSpy;
}

describe("Screen 7: Replay correction", () => {
  it("steps through each attempt with its stage, outcome, error and plan change", async () => {
    await openReplay(REPLAY);
    const step = screen.getByTestId("replay-step");
    expect(step).toHaveTextContent("Step 1 of 2 · Validation");
    expect(step).toHaveTextContent("Not executed");
    expect(step).toHaveTextContent("has no column named 'region'");
    expect(step).toHaveTextContent("No SQL: this attempt's query did not reach the data.");
    expect(screen.getByRole("button", { name: "Previous" })).toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(step).toHaveTextContent("Step 2 of 2 · Execution and checks");
    expect(step).toHaveTextContent("Answer released");
    expect(step).toHaveTextContent("customers.region");
    expect(within(step).getByText(/SELECT/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
    expect(screen.getByText("Final outcome: Answer released")).toBeInTheDocument();
  });

  it("shows the three RC-22 labels as recorded", async () => {
    await openReplay(CHECKS_FAILED);
    const step = screen.getByTestId("replay-step");
    expect(step).toHaveTextContent("Executed but failed checks");
    expect(step).toHaveTextContent("Failed checks: row_multiplication");
    expect(step).toHaveTextContent("SELECT"); // it ran, so its SQL is shown
  });

  it("selects an attempt directly and marks the selected one", async () => {
    await openReplay(REPLAY);
    const attempts = screen.getByRole("group", { name: "Attempts" });
    fireEvent.click(within(attempts).getByRole("button", { name: "Attempt 2" }));
    expect(within(attempts).getByRole("button", { name: "Attempt 2" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("replay-step")).toHaveTextContent("Step 2 of 2");
  });

  it("reads the record once and says it does not rerun anything", async () => {
    const fetchSpy = await openReplay(REPLAY);
    expect(screen.getByText(REPLAY.note)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Replay correction/ }));
    fireEvent.click(screen.getByRole("button", { name: /Replay correction/ }));
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const methods = fetchSpy.mock.calls.map(([, init]) => (init?.method ?? "GET").toUpperCase());
    expect(methods).toEqual(["GET"]); // no POST: nothing is asked or run again
  });

  it("is labelled Attempt replay on the No answer screen and shows no SQL or plan change there", async () => {
    mockApi({ "GET /questions/q1/replay": { body: { question_id: "q1", replay: CHECKS_FAILED } } });
    render(<ReplayPanel questionId="q1" label="Attempt replay" details={false} />);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: /Attempt replay/ })));
    const step = screen.getByTestId("replay-step");
    expect(step).toHaveTextContent("Executed but failed checks");
    expect(step).toHaveTextContent("Failed result checks");
    expect(step).not.toHaveTextContent("SELECT"); // POLICY P-3: SQL only in How I got this and Replay correction
    expect(screen.queryByText("Plan change:")).toBeNull();
  });

  it("never shows a result table for a failed attempt", async () => {
    await openReplay(CHECKS_FAILED);
    expect(screen.queryByRole("table")).toBeNull();
  });
});

describe("Accessibility scan (Issue #43, RC-14)", () => {
  it("the open replay passes the WCAG 2.1 A/AA scan and the keyboard check", async () => {
    await openReplay(REPLAY);
    await screen.findByTestId("replay-step");
    await expectAccessible();
  });
});
