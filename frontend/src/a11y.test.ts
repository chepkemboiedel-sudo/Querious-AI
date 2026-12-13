// Issue #43: the keyboard check itself catches what it should.
import { describe, expect, it } from "vitest";
import { keyboardProblems } from "./a11y";

function html(markup: string): Element {
  const root = document.createElement("div");
  root.innerHTML = markup;
  return root;
}

describe("The keyboard check", () => {
  it("passes native controls", () => {
    expect(keyboardProblems(html('<button>Ask</button><a href="#x">Link</a><input aria-label="q">'))).toEqual([]);
  });
  it("flags a positive tabindex, an unfocusable widget and a native control taken out of the tab order", () => {
    const found = keyboardProblems(html('<div tabindex="2">a</div><div role="button">b</div><button tabindex="-1">c</button>'));
    expect(found).toHaveLength(3);
  });
});
