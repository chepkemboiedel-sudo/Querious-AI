// Issue #43 (TMP-35, RC-14): the automated accessibility scan, shared by every screen's tests.
import axe from "axe-core";
import { expect } from "vitest";

/** WCAG 2.1 level A and AA rules. */
export const WCAG_21_AA = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"];

/**
 * Runs axe-core's WCAG 2.1 A/AA rules and the keyboard check on what is rendered, and fails with every
 * problem listed.
 * Colour contrast is off here because jsdom computes no colours or layout; `contrast.test.ts`
 * checks the palette's text and background pairs instead.
 */
export async function expectAccessible(root: Element = document.body): Promise<void> {
  expect(keyboardProblems(root)).toEqual([]);
  const results = await axe.run(root, {
    runOnly: { type: "tag", values: WCAG_21_AA },
    rules: { "color-contrast": { enabled: false } },
    resultTypes: ["violations"],
  });
  const found = results.violations.map(
    (v) => `${v.id} (${v.impact}): ${v.help} at ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`,
  );
  expect(found).toEqual([]);
}

const NATIVE = "button, a[href], input, select, textarea, summary";
const WIDGET_ROLES = ["button", "link", "checkbox", "radio", "switch", "tab", "menuitem", "option", "textbox"];

/**
 * The keyboard check (WCAG 2.1.1, 2.4.3): every control can be reached with Tab and nothing breaks
 * the reading order. jsdom cannot press Tab, so this checks what decides tab reachability:
 * - no positive tabindex (it reorders focus);
 * - an element that is not native but has a widget role (or an onclick attribute) must be focusable.
 *   React onClick handlers are not visible in the DOM; the browser Tab walk covers those;
 * - a native control is not removed from the tab order with tabindex="-1".
 */
export function keyboardProblems(root: Element = document.body): string[] {
  const problems: string[] = [];
  const describe = (el: Element) => `<${el.tagName.toLowerCase()}> "${(el.textContent ?? "").trim().slice(0, 40)}"`;
  for (const el of Array.from(root.querySelectorAll("*"))) {
    const tabindex = el.getAttribute("tabindex");
    if (tabindex !== null && Number(tabindex) > 0) problems.push(`positive tabindex on ${describe(el)}`);
    const role = el.getAttribute("role");
    const native = el.matches(NATIVE);
    if (!native && ((role && WIDGET_ROLES.includes(role)) || el.hasAttribute("onclick")) && tabindex === null) {
      problems.push(`not keyboard-focusable: ${describe(el)}`);
    }
    if (native && tabindex === "-1" && !el.closest("[aria-hidden='true']")) {
      problems.push(`removed from the tab order: ${describe(el)}`);
    }
  }
  return problems;
}
