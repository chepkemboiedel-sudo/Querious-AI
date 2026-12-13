/// <reference types="node" />
// Issue #43 (TMP-35, RC-14): WCAG 2.1 AA colour contrast for every text and background pair in styles.css.
// jsdom computes no colours, so axe's colour-contrast rule cannot run in the component tests.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

// Read from disk: Vitest replaces CSS imports with empty modules. Tests run from frontend/.
const css = readFileSync(resolve(process.cwd(), "src/styles.css"), "utf8");

const token = (name: string) => {
  const found = css.match(new RegExp(`--${name}:\\s*(#[0-9a-fA-F]{6})`));
  if (!found) throw new Error(`no --${name} in styles.css`);
  return found[1];
};

function luminance(hex: string): number {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255);
  const lin = (c: number) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
}
function contrast(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

/** Every light surface text can sit on (cards, page, tinted panels and states). */
const LIGHT = {
  card: "#ffffff", page: token("page"), drop: "#f6fbfa", preview: "#eef7f6", readAs: "#f1f4f8",
  attempt: "#fdf6f3", attemptRan: "#fdf9ec", selected: token("teal-soft"), lineSoft: token("line-soft"),
  error: token("error-bg"), replaySql: "#f6f8fa", supportLow: "#fdf1e3",
};
/** Text colours used on light surfaces. */
const ON_LIGHT = {
  ink: token("ink"), navy: token("navy"), body: token("body"), muted: token("muted"), teal: token("teal"),
  tealDark: token("teal-dark"), errorInk: token("error-ink"), subtle: "#4f5b6c", errorIcon: "#a33a1f",
  cant: "#8c2f17", warning: "#8a4207", supportLow: "#7a3c06",
};
/** The sidebar: its text on navy and on the current item. */
const DARK = { navy: token("navy"), current: "#23385a" };
const ON_DARK = { text: "#e8eef5", meta: "#c9d3e0", change: "#8fdcd3", disabled: "#a9b6c7" };

describe("Colour contrast (WCAG 2.1 AA, RC-14)", () => {
  it.each(Object.entries(ON_LIGHT))("%s text is at least 4.5:1 on every light surface", (_, fg) => {
    for (const [surface, bg] of Object.entries(LIGHT)) expect(contrast(fg, bg), surface).toBeGreaterThanOrEqual(4.5);
  });

  it.each(Object.entries(ON_DARK))("sidebar %s text is at least 4.5:1 on navy and on the current item", (_, fg) => {
    for (const bg of Object.values(DARK)) expect(contrast(fg, bg)).toBeGreaterThanOrEqual(4.5);
  });

  it("button text is at least 4.5:1", () => {
    expect(contrast("#ffffff", "#0f7c74")).toBeGreaterThanOrEqual(4.5); // primary button
    expect(contrast("#ffffff", token("teal"))).toBeGreaterThanOrEqual(4.5); // brand mark, hovered change
  });

  it("the start title's accent is at least 3:1 as large text on the page", () => {
    expect(contrast("#0f7c74", token("page"))).toBeGreaterThanOrEqual(3);
  });

  it("focus rings are at least 3:1 against what they sit on (non-text, 1.4.11)", () => {
    for (const bg of Object.values(LIGHT)) expect(contrast(token("teal"), bg)).toBeGreaterThanOrEqual(3);
    const sidebarRing = css.match(/\.sidebar :focus-visible\s*\{[^}]*outline-color:\s*(#[0-9a-fA-F]{6})/);
    expect(sidebarRing).not.toBeNull();
    for (const bg of Object.values(DARK)) expect(contrast(sidebarRing![1], bg)).toBeGreaterThanOrEqual(3);
  });
});
