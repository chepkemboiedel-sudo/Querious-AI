import { useEffect, useState } from "react";
import { getHistory, type HistoryRow } from "../api";

type Loaded = { state: "loading" } | { state: "ready"; rows: HistoryRow[] } | { state: "error" };

interface Props {
  onOpen: (row: HistoryRow) => void;
  /** A note about the last row opened, such as a question that was waiting for a choice. */
  note?: string;
}

const when = (iso: string) =>
  new Date(iso).toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });

/**
 * History (screen 9; TMP-30, Issue #39; US-08). Every question asked on this computer, read from the
 * local audit log, newest first. Opening one shows its recorded answer or failure, evidence and
 * replay: nothing is rerun and no AI is called (POLICY P-7). There is no clear-history button
 * (POLICY D-4).
 */
export default function HistoryScreen({ onOpen, note }: Props) {
  const [loaded, setLoaded] = useState<Loaded>({ state: "loading" });
  useEffect(() => {
    let live = true;
    getHistory().then(
      (rows) => live && setLoaded({ state: "ready", rows }),
      () => live && setLoaded({ state: "error" }),
    );
    return () => {
      live = false;
    };
  }, []);

  return (
    <section aria-labelledby="history-title" className="history">
      <h2 id="history-title" className="visually-hidden">
        Previous questions
      </h2>
      <p className="muted">Saved on this computer. Open any question to see its answer, verification support and replay.</p>
      {note && (
        <p className="small" role="status">
          {note}
        </p>
      )}
      {loaded.state === "loading" && <p className="muted small">Loading your questions…</p>}
      {loaded.state === "error" && (
        <p className="small" role="status">
          Your saved questions could not be loaded.
        </p>
      )}
      {loaded.state === "ready" && loaded.rows.length === 0 && (
        <p className="small">No questions yet. Each question you ask is saved here.</p>
      )}
      {loaded.state === "ready" && loaded.rows.length > 0 && (
        <ul className="history-list">
          {loaded.rows.map((row) => (
            <li key={row.question_id}>
              <button type="button" className="history-row card" onClick={() => onOpen(row)}>
                <span className="history-main">
                  <span className="history-question">{row.question}</span>
                  <span className="muted small">
                    {when(row.asked_at)} · {row.question_id}
                  </span>
                </span>
                <span className="history-meta small">
                  <span className="history-status">{row.status}</span>
                  {row.support && <span>Support: {row.support}</span>}
                  {row.clarified && <span>Clarified: {row.clarified}</span>}
                  <span>{row.rating_label}</span>
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
