// Issue #36 (TMP-26): the capability and risk preview on screen 5 and in the "Ask your data" card.
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { PlanPreview, QuestionStatus } from "./api";
import AskScreen from "./components/AskScreen";
import WorkingScreen from "./components/WorkingScreen";
import { SAMPLE, SAMPLE_TERMS } from "./test-helpers";
import { expectAccessible } from "./a11y";

const PREVIEWS: Record<PlanPreview["risk_class"], PlanPreview> = {
  low: { attempt: 1, operations: ["count"], risk_class: "low", risk_label: "Low",
    reason: "The plan counts rows of one table.", extra_checks: [] },
  medium: { attempt: 1, operations: ["total", "grouping by category"], risk_class: "medium", risk_label: "Medium",
    reason: "The plan aggregates values other than a row count. The plan groups rows.",
    extra_checks: ["Each calculation fits its column's type", "The grouping matches the question"] },
  high: { attempt: 1, operations: ["total", "grouping by city", "declared join"], risk_class: "high",
    risk_label: "High", reason: "The plan combines tables through a declared join.",
    extra_checks: ["The join matches its declared relationship", "The groups add up to an independent recount"] },
};

const working = (stage: QuestionStatus["stage"], preview: PlanPreview | null = null, attempt = 1): QuestionStatus =>
  ({ question_id: "q1", state: "working", stage, attempt, max_attempts: 3, preview }) as QuestionStatus;

// Wording that would promise accuracy or speed (RC-20, POLICY E-1), or show SQL (RC-13).
const PROMISE = /\b(correct|accurate|guaranteed?|certain|fast|quick|instant|\d+ ?seconds?)\b|\bSELECT\b/i;

describe("Screen 5: the capability and risk preview", () => {
  it.each(["low", "medium", "high"] as const)("shows a %s-risk preview in the Working card and the Ask card", (level) => {
    const preview = PREVIEWS[level];
    render(<WorkingScreen question="Total?" status={working("running", preview)} onAskAnother={() => {}} />);
    const block = screen.getByRole("status", { name: "Plan checked, preview before running" });
    expect(block).toHaveTextContent(`· ${preview.risk_label} risk.`);
    expect(within(block).getByText(preview.reason)).toBeInTheDocument();
    const ask = screen.getByRole("region", { name: "Ask your data" });
    expect(within(ask).getByText(new RegExp(`· ${preview.risk_label} risk$`))).toBeInTheDocument();
    if (preview.extra_checks.length) {
      expect(block).toHaveTextContent(preview.extra_checks[0]);
    } else {
      expect(block).toHaveTextContent("none beyond the checks every query gets");
    }
  });

  it("promises neither accuracy nor timing, and shows no SQL", () => {
    for (const preview of Object.values(PREVIEWS)) {
      const { unmount } = render(
        <WorkingScreen question="Total?" status={working("running", preview)} onAskAnother={() => {}} />,
      );
      const block = screen.getByRole("status", { name: "Plan checked, preview before running" });
      const claims = (block.textContent ?? "").replace("it does not promise accuracy or timing", "");
      expect(claims).not.toMatch(PROMISE);
      expect(block).toHaveTextContent("it does not promise accuracy or timing");
      unmount();
    }
  });

  it("shows no preview before the plan is checked", () => {
    render(<WorkingScreen question="Total?" status={working("planning")} onAskAnother={() => {}} />);
    expect(screen.queryByRole("status", { name: "Plan checked, preview before running" })).toBeNull();
    expect(screen.getByText("Operations and risk are previewed before anything runs.")).toBeInTheDocument();
  });

  it("replaces the preview when a corrected plan is checked", () => {
    const { rerender } = render(
      <WorkingScreen question="Total?" status={working("running", PREVIEWS.low)} onAskAnother={() => {}} />,
    );
    expect(screen.getByRole("region", { name: "Ask your data" })).toHaveTextContent("Count · Low risk");
    rerender(<WorkingScreen question="Total?" status={working("planning", null, 2)} onAskAnother={() => {}} />);
    expect(screen.queryByRole("status", { name: "Plan checked, preview before running" })).toBeNull();
    rerender(<WorkingScreen question="Total?" status={working("running", { ...PREVIEWS.medium, attempt: 2 }, 2)} onAskAnother={() => {}} />);
    expect(screen.getByRole("region", { name: "Ask your data" })).toHaveTextContent("Total + grouping by category · Medium risk");
    expect(screen.queryByText("Count · Low risk")).toBeNull();
  });

  it("has no button that waits for the user before the query runs", () => {
    render(<WorkingScreen question="Total?" status={working("running", PREVIEWS.high)} onAskAnother={() => {}} />);
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("tells the user on the Ask screen that a preview comes before anything runs", () => {
    render(<AskScreen dataset={SAMPLE} layer={SAMPLE_TERMS} onAsk={() => {}} />);
    const card = screen.getByRole("form", { name: "Ask your data" });
    expect(card).toHaveTextContent("Operations and risk are previewed before anything runs.");
  });
});

describe("Accessibility scan (Issue #43, RC-14)", () => {
  it("the preview passes the WCAG 2.1 A/AA scan and the keyboard check", async () => {
    render(<WorkingScreen question="Total?" status={working("running", PREVIEWS.high)} onAskAnother={() => {}} />);
    await expectAccessible();
  });
});
