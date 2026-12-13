/// <reference types="node" />
// Issue #43 follow-up: in development the browser reaches the API only through Vite's proxy, so
// every path the frontend calls must be proxied. /history (#39) was missing, which broke History
// under `npm run dev` while every component test (mocked fetch) still passed.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import config from "../vite.config";

// Tests run from frontend/.
const api = readFileSync(resolve(process.cwd(), "src/api.ts"), "utf8");

describe("Dev proxy", () => {
  it("proxies the first segment of every path the frontend calls", () => {
    const called = new Set(
      [...api.matchAll(/request(?:<[^>]*>)?\(\s*[`"'](\/[a-z-]+)/g), ...api.matchAll(/fetch\(\s*[`"'](\/[a-z-]+)/g)].map(
        (m) => m[1],
      ),
    );
    expect(called.size).toBeGreaterThan(0);
    const proxied = Object.keys((config as { server?: { proxy?: Record<string, unknown> } }).server?.proxy ?? {});
    expect([...called].filter((path) => !proxied.includes(path))).toEqual([]);
  });

  it("includes /history", () => {
    expect(api).toContain("/history");
    expect(Object.keys((config as { server: { proxy: Record<string, unknown> } }).server.proxy)).toContain("/history");
  });
});
