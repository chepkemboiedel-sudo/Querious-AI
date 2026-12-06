// Decides whether a result can be drawn as a chart, and which kind (Issue #25; RC-14).
// A chart is offered only when the result has one label column and a number column, with at
// least two rows: a line for dates or months in order, bars otherwise. Anything else is shown
// as a table alone. Every chart is paired with its table.
import type { Answer } from "./api";

export interface ChartSpec {
  kind: "bar" | "line";
  labelIndex: number;
  valueIndex: number;
  labelName: string;
  valueName: string;
  data: { label: string; value: number }[];
}

const DATE_LIKE = /^\d{4}-\d{2}(-\d{2})?([T ][\d:.]+Z?)?$/;

export function chartFor(answer: Answer): ChartSpec | null {
  if (answer.status !== "answered" || answer.rows.length < 2) return null;
  const numeric = answer.columns.map((_, i) => answer.rows.every((r) => typeof r[i] === "number"));
  const valueIndex = numeric.findIndex(Boolean);
  const labelIndexes = numeric.flatMap((isNumber, i) => (isNumber ? [] : [i]));
  if (valueIndex < 0 || labelIndexes.length !== 1) return null;
  const labelIndex = labelIndexes[0];
  if (answer.rows.some((r) => r[labelIndex] === null || r[labelIndex] === undefined)) return null;

  const labels = answer.rows.map((r) => String(r[labelIndex]));
  const dated = labels.every((l) => DATE_LIKE.test(l));
  return {
    kind: dated ? "line" : "bar",
    labelIndex,
    valueIndex,
    labelName: answer.columns[labelIndex],
    valueName: answer.columns[valueIndex],
    data: answer.rows.map((r, i) => ({ label: labels[i], value: r[valueIndex] as number })),
  };
}
