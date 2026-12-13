import { useEffect, useRef, useState } from "react";
import {
  ApiError,
  UNREACHABLE_MESSAGE,
  askQuestion,
  chooseMeaning,
  getActiveDataset,
  getTerms,
  pollQuestion,
  reopenQuestion,
  type Dataset,
  type HistoryRow,
  type Rating,
  type QuestionStatus,
} from "./api";
import AnswerFeedback from "./components/AnswerFeedback";
import AnswerScreen from "./components/AnswerScreen";
import FollowUps from "./components/FollowUps";
import EvidenceCards from "./components/EvidenceCards";
import AskScreen from "./components/AskScreen";
import ClarifyScreen from "./components/ClarifyScreen";
import DataOverview, { type TermsState } from "./components/DataOverview";
import FailureScreen from "./components/FailureScreen";
import HistoryScreen from "./components/HistoryScreen";
import Sidebar, { type NavTarget } from "./components/Sidebar";
import StartScreen from "./components/StartScreen";
import WorkingScreen from "./components/WorkingScreen";

type Screen = "checking" | "start" | NavTarget | "working" | "clarify" | "answer" | "failure";

const errorText = (error: unknown) => (error instanceof ApiError ? error.message : UNREACHABLE_MESSAGE);

export default function App() {
  const [screen, setScreen] = useState<Screen>("checking");
  const [dataset, setDataset] = useState<Dataset | null>(null);
  const [terms, setTerms] = useState<TermsState>({ status: "loading" });
  // Each load gets a number, so a late terms reply for a replaced dataset is ignored.
  const loadCount = useRef(0);
  const [question, setQuestion] = useState("");
  const [status, setStatus] = useState<QuestionStatus | null>(null);
  const [runError, setRunError] = useState<string | undefined>();
  const [askError, setAskError] = useState<string | undefined>();
  const [draft, setDraft] = useState("");
  const [questionId, setQuestionId] = useState<string | null>(null);
  const [choosing, setChoosing] = useState(false);
  const [choiceError, setChoiceError] = useState<string | undefined>();
  const [historyNote, setHistoryNote] = useState<string | undefined>();
  // The latest recorded rating of a reopened answer; a new answer starts unrated (Issue #40).
  const [rating, setRating] = useState<Rating | null>(null);
  // Polling of a replaced question stops: each run gets its own controller.
  const polling = useRef<AbortController | null>(null);

  useEffect(() => () => polling.current?.abort(), []);

  async function ask(text: string) {
    polling.current?.abort();
    const controller = new AbortController();
    polling.current = controller;
    setAskError(undefined);
    let questionId: string;
    try {
      questionId = await askQuestion(text);
    } catch (error) {
      setAskError(errorText(error));
      return;
    }
    setQuestion(text);
    setQuestionId(questionId);
    setRating(null);
    await follow(questionId, controller);
  }

  /** Show Working and poll the question until it finishes or needs a choice. */
  async function follow(questionId: string, controller: AbortController) {
    setStatus(null);
    setRunError(undefined);
    setScreen("working");
    try {
      const final = await pollQuestion(questionId, (s) => !controller.signal.aborted && setStatus(s), {
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      // A finished answer moves to screen 6; more than one meaning moves to screen 4 (nothing
      // has run); no answer moves to screen 8 (Honest failure or the service-unavailable state).
      if (final.state === "done") setScreen("answer");
      if (final.state === "failed") setScreen("failure");
      if (final.state === "clarify") {
        setChoiceError(undefined);
        setScreen("clarify");
      }
    } catch (error) {
      if (!controller.signal.aborted) setRunError(errorText(error));
    }
  }

  async function choose(alternativeId: number) {
    if (!questionId) return;
    polling.current?.abort();
    const controller = new AbortController();
    polling.current = controller;
    setChoosing(true);
    setChoiceError(undefined);
    try {
      await chooseMeaning(questionId, alternativeId);
    } catch (error) {
      setChoiceError(errorText(error));
      return;
    } finally {
      setChoosing(false);
    }
    await follow(questionId, controller);
  }

  /**
   * Reopen a question from History (screen 9; Issue #39): its recorded answer or failure, shown on
   * the same screens, with its evidence and replay read from the audit log. Nothing is rerun and no
   * AI is called (POLICY P-7).
   */
  async function reopen(row: HistoryRow) {
    polling.current?.abort();
    setHistoryNote(undefined);
    let reopened;
    try {
      reopened = await reopenQuestion(row.question_id);
    } catch (error) {
      setHistoryNote(errorText(error));
      return;
    }
    if (!reopened.status || (reopened.status.state !== "done" && reopened.status.state !== "failed")) {
      setHistoryNote("This question was waiting for you to choose a meaning, so it has no answer. Ask it again to choose.");
      return;
    }
    setQuestion(row.question);
    setQuestionId(row.question_id);
    setRating(reopened.record.rating);
    setStatus(reopened.status);
    setScreen(reopened.status.state === "done" ? "answer" : "failure");
  }

  /** "None of these, rephrase": record that no meaning fit (runs nothing) and go back to Ask. */
  function rephraseFromClarify() {
    if (questionId) chooseMeaning(questionId, null).catch(() => undefined);
    setDraft(question);
    setScreen("ask");
  }

  // The last loaded dataset is kept after a restart (ARCHITECTURE §8), so reopen it.
  useEffect(() => {
    let cancelled = false;
    getActiveDataset()
      .then((active) => {
        if (cancelled) return;
        if (active) showDataset(active);
        else setScreen("start");
      })
      .catch(() => {
        if (!cancelled) setScreen("start");
      });
    return () => {
      cancelled = true;
    };
  }, []);

  function showDataset(loaded: Dataset) {
    setDataset(loaded);
    setScreen("overview");
    setTerms({ status: "loading" });
    const thisLoad = ++loadCount.current;
    getTerms()
      .then((layer) => {
        if (thisLoad === loadCount.current) setTerms({ status: "ready", layer });
      })
      .catch((error: unknown) => {
        if (thisLoad !== loadCount.current) return;
        setTerms({ status: "error", message: errorText(error) });
      });
  }

  if (screen === "checking") {
    return (
      <main className="checking">
        <p role="status">Opening Querious…</p>
      </main>
    );
  }

  if (screen === "start" || !dataset) {
    return (
      <main className="start-main">
        <StartScreen onLoaded={showDataset} onCancel={dataset ? () => setScreen("overview") : undefined} />
      </main>
    );
  }

  const current: NavTarget = screen === "overview" ? "overview" : screen === "history" ? "history" : "ask";
  const title =
    screen === "overview"
      ? "Data overview"
      : screen === "history"
        ? "History"
        : screen === "answer"
          ? "Answer"
          : screen === "failure"
            ? "No answer"
            : "Ask a question";

  return (
    <div className="workspace">
      <Sidebar
        dataset={dataset}
        current={current}
        onNavigate={(target) => {
          if (target === "ask") setDraft("");
          if (target === "history") setHistoryNote(undefined);
          setScreen(target);
        }}
        onChangeDataset={() => setScreen("start")}
      />
      <main className="workspace-main" id="main">
        <header className="page-header">
          <div>
            <span className="eyebrow">{dataset.name}</span>
            <h1>{title}</h1>
          </div>
          <span className="badge">
            <span aria-hidden="true" className="badge-dot" />
            Local · Read-only
          </span>
        </header>
        {screen === "overview" && <DataOverview dataset={dataset} terms={terms} />}
        {screen === "history" && <HistoryScreen onOpen={reopen} note={historyNote} />}
        {screen === "ask" && (
          <AskScreen
            dataset={dataset}
            layer={terms.status === "ready" ? terms.layer : null}
            onAsk={ask}
            error={askError}
            initialQuestion={draft}
          />
        )}
        {screen === "working" && (
          <WorkingScreen
            question={question}
            status={status}
            error={runError}
            onAskAnother={() => {
              polling.current?.abort();
              setDraft("");
              setScreen("ask");
            }}
          />
        )}
        {screen === "clarify" && status?.state === "clarify" && (
          <ClarifyScreen
            key={status.question_id}
            question={question}
            alternatives={status.alternatives}
            onContinue={choose}
            onRephrase={rephraseFromClarify}
            busy={choosing}
            error={choiceError}
          />
        )}
        {screen === "failure" && status?.state === "failed" && (
          <FailureScreen
            question={question}
            status={status}
            onRephrase={() => {
              setDraft(question);
              setScreen("ask");
            }}
            onTryAgain={() => ask(question)}
            onAsk={(suggested) => ask(suggested)}
            onSeeData={() => setScreen("overview")}
          />
        )}
        {screen === "answer" && status?.state === "done" && (
          <>
            <AnswerScreen
              question={question}
              answer={status.answer}
              onRephrase={() => {
                setDraft(question);
                setScreen("ask");
              }}
              feedback={<AnswerFeedback key={status.question_id} questionId={status.question_id} initial={rating} />}
            />
            {/* Screen 6's follow-up chips (TMP-32, Issue #41): each is asked as a new question. */}
            <FollowUps followUps={status.answer.follow_ups ?? []} onAsk={ask} />
            {/* Screen 7, directly below the answer (TMP-27, Issue #6). */}
            <EvidenceCards key={status.question_id} questionId={status.question_id} answer={status.answer} />
          </>
        )}
      </main>
    </div>
  );
}
