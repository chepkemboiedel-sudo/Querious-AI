// Issue #23: the browser polls the question's stage about every 500 ms (OD-6, AR-12).
import { afterEach, describe, expect, it, vi } from "vitest";
import { POLL_INTERVAL_MS, askQuestion, pollQuestion, type QuestionStatus } from "./api";

function reply(body: unknown) {
  return Promise.resolve(new Response(JSON.stringify(body), { status: 200 }));
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("question polling", () => {
  it("polls about every 500 ms through the stages until the run finishes", async () => {
    vi.useFakeTimers();
    const stages: QuestionStatus[] = [
      { question_id: "q", state: "working", stage: "understanding" },
      { question_id: "q", state: "working", stage: "planning" },
      { question_id: "q", state: "working", stage: "checking" },
      { question_id: "q", state: "working", stage: "running" },
      {
        question_id: "q", state: "done", stage: "running",
        answer: { status: "empty", headline: null, summary: null, message: "No rows matched.",
          how_i_read: [], plan_steps: [], columns: [], rows: [], row_count: 0, truncated: false },
      },
    ];
    const fetchMock = vi.fn(() => reply(stages.shift()));
    vi.stubGlobal("fetch", fetchMock);
    const seen: string[] = [];
    const done = pollQuestion("q", (s) => seen.push(s.stage ?? ""));

    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS - 1);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 3);

    expect((await done).state).toBe("done");
    expect(seen).toEqual(["understanding", "planning", "checking", "running", "running"]);
    expect(POLL_INTERVAL_MS).toBe(500);
    expect(fetchMock).toHaveBeenCalledWith("/questions/q", undefined);
  });

  it("posts the question and returns its id", async () => {
    const fetchMock = vi.fn(() => reply({ question_id: "abc" }));
    vi.stubGlobal("fetch", fetchMock);
    expect(await askQuestion("Total sales?")).toBe("abc");
    const [path, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(path).toBe("/questions");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({ question: "Total sales?" });
  });
});
