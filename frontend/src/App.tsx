import { useEffect, useRef, useState } from "react";
import {
  ApiError,
  UNREACHABLE_MESSAGE,
  askQuestion,
  getActiveDataset,
  getTerms,
  pollQuestion,
  type Dataset,
  type QuestionStatus,
} from "./api";
import AskScreen from "./components/AskScreen";
import DataOverview, { type TermsState } from "./components/DataOverview";
import Sidebar, { type NavTarget } from "./components/Sidebar";
import StartScreen from "./components/StartScreen";
import WorkingScreen from "./components/WorkingScreen";

type Screen = "checking" | "start" | NavTarget | "working";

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
    setStatus(null);
    setRunError(undefined);
    setScreen("working");
    try {
      await pollQuestion(questionId, (s) => !controller.signal.aborted && setStatus(s), { signal: controller.signal });
    } catch (error) {
      if (!controller.signal.aborted) setRunError(errorText(error));
    }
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

  const current: NavTarget = screen === "overview" ? "overview" : "ask";
  const title = screen === "overview" ? "Data overview" : "Ask a question";

  return (
    <div className="workspace">
      <Sidebar
        dataset={dataset}
        current={current}
        onNavigate={(target) => setScreen(target)}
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
        {screen === "ask" && (
          <AskScreen
            dataset={dataset}
            layer={terms.status === "ready" ? terms.layer : null}
            onAsk={ask}
            error={askError}
          />
        )}
        {screen === "working" && (
          <WorkingScreen
            question={question}
            status={status}
            error={runError}
            onAskAnother={() => {
              polling.current?.abort();
              setScreen("ask");
            }}
          />
        )}
      </main>
    </div>
  );
}
