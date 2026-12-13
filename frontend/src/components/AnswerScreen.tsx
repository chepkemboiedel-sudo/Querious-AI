import { useState, type ReactNode } from "react";
import { Bar, BarChart, CartesianGrid, Line, LineChart, Tooltip, XAxis, YAxis } from "recharts";
import type { Answer, Meaning } from "../api";
import { chartFor, type ChartSpec } from "../chart";

/** The meaning chosen on the Clarify screen, in the backend's templated words (Issue #27). */
export function chosenMeaningText(meaning: Meaning): string {
  const parts = [meaning.measure];
  if (meaning.grouping) parts.push(`grouped by ${meaning.grouping}`);
  if (meaning.time_period) parts.push(`time period: ${meaning.time_period}`);
  return `Meaning selected by you: ${parts.join("; ")}.`;
}

interface Props {
  question: string;
  answer: Answer;
  onRephrase: () => void;
  /** The feedback buttons (screen 10, Issue #40), at the foot of the answer card. */
  feedback?: ReactNode;
}

const CHART_WIDTH = 640;
const CHART_HEIGHT = 280;

function formatCell(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "number") return value.toLocaleString("en-US", { maximumFractionDigits: 2 });
  return String(value);
}

function ResultChart({ spec }: { spec: ChartSpec }) {
  const description = `${spec.kind === "line" ? "Line" : "Bar"} chart of ${spec.valueName} by ${spec.labelName}. The same values are in the table below.`;
  const common = { width: CHART_WIDTH, height: CHART_HEIGHT, data: spec.data, margin: { top: 8, right: 16, bottom: 8, left: 8 } };
  return (
    <figure className="answer-chart">
      <div className="chart-scroll" role="img" aria-label={description}>
        {spec.kind === "line" ? (
          <LineChart {...common}>
            <CartesianGrid stroke="#eef2f5" vertical={false} />
            <XAxis dataKey="label" tick={{ fill: "#3e4a5c", fontSize: 13 }} />
            <YAxis tick={{ fill: "#3e4a5c", fontSize: 13 }} />
            <Tooltip />
            <Line type="monotone" dataKey="value" name={spec.valueName} stroke="#0e6f69" strokeWidth={2} dot />
          </LineChart>
        ) : (
          <BarChart {...common}>
            <CartesianGrid stroke="#eef2f5" vertical={false} />
            <XAxis dataKey="label" tick={{ fill: "#3e4a5c", fontSize: 13 }} />
            <YAxis tick={{ fill: "#3e4a5c", fontSize: 13 }} />
            <Tooltip />
            <Bar dataKey="value" name={spec.valueName} fill="#0e6f69" radius={[4, 4, 0, 0]} />
          </BarChart>
        )}
      </div>
      <figcaption className="muted small">
        {spec.valueName} by {spec.labelName}
      </figcaption>
    </figure>
  );
}

/**
 * Screen 6 (Answer): the headline, the summary, "How I read your question" and the result
 * as a chart (when its shape supports one) and always as a table (US-03, RC-13, RC-14). Every
 * value here comes from the executed result (P-1); an empty result shows "no rows matched"
 * and no number (P-8). No SQL and no raw plan (RC-13).
 */
export default function AnswerScreen({ question, answer, onRephrase, feedback }: Props) {
  const [showTable, setShowTable] = useState(true);
  const empty = answer.status === "empty";
  const spec = empty ? null : chartFor(answer);

  return (
    <section aria-labelledby="answer-title" className="card answer">
      <div className="answer-head">
        <h2 id="answer-title" className="eyebrow">
          Answer
        </h2>
        <span className="muted small">“{question}”</span>
      </div>

      {empty ? (
        <p className="answer-headline" role="status">
          {answer.message}
        </p>
      ) : (
        <>
          <p className="answer-headline">{answer.headline}</p>
          {answer.summary && <p className="answer-summary">{answer.summary}</p>}
          {answer.message && <p className="muted small">{answer.message}</p>}
        </>
      )}

      <div className="read-as">
        <h3>How I read your question</h3>
        <ul>
          {answer.chosen_meaning && (
            <li className="chosen-meaning">{chosenMeaningText(answer.chosen_meaning)}</li>
          )}
          {answer.how_i_read.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
        <button type="button" className="link-button" onClick={onRephrase}>
          Not what you meant? Rephrase
        </button>
      </div>

      {spec && <ResultChart spec={spec} />}

      {!empty && (
        <div className="answer-table">
          <button
            type="button"
            className="disclosure"
            aria-expanded={showTable}
            aria-controls="result-table"
            onClick={() => setShowTable((v) => !v)}
          >
            <span aria-hidden="true">{showTable ? "▾ " : "▸ "}</span>
            {showTable ? "Hide the underlying table" : "View the underlying table"}
          </button>
          {showTable && (
            <div id="result-table" className="table-scroll">
              <table>
                <caption className="muted small">
                  {answer.row_count.toLocaleString("en-US")} {answer.row_count === 1 ? "row" : "rows"}
                </caption>
                <thead>
                  <tr>
                    {answer.columns.map((c) => (
                      <th key={c} scope="col">
                        {c}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {answer.rows.map((row, r) => (
                    <tr key={r}>
                      {row.map((cell, c) => (
                        <td key={c} className={typeof cell === "number" ? "num" : undefined}>
                          {formatCell(cell)}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}
      {feedback}
    </section>
  );
}
