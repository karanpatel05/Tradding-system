import { useEffect, useState } from "react";
import { api } from "../../api.js";
import BacktestOverview from "./BacktestOverview.jsx";
import FullBacktestOverview from "./FullBacktestOverview.jsx";
import ReplayReport from "./ReplayReport.jsx";
import ResearchReport from "./ResearchReport.jsx";
import SavedBacktest from "./SavedBacktest.jsx";

const dateFormat = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const displayDate = (date) => dateFormat.format(new Date(date + "T12:00:00Z"));
const DAILY_REPORT_POLL_MS = 60 * 1000;
const dailyTitles = { "research-period": "SPY daily backtest", "daily-backtest": "QQQ daily backtest" };
const FULL_BACKTEST = "full-backtest";

function LoadError({ message, retry }) {
  return (
    <div className="bt-load-error">
      <p role="alert">Could not load backtest results. {message}</p>
      <button className="btn tiny" onClick={retry}>Try again</button>
    </div>
  );
}

function Replay({ strategyKey, id, daily, onCatalogUpdate }) {
  const [report, setReport] = useState(null);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let active = true;
    let pending = false;
    async function load(refreshCatalog) {
      if (pending) return;
      pending = true;
      try {
        const [data, catalog] = await Promise.all([
          api.backtestReport(strategyKey, id),
          refreshCatalog && onCatalogUpdate ? api.backtestReports(strategyKey) : null,
        ]);
        if (active) {
          setReport(data);
          setError("");
          if (catalog?.reports.some((item) => item.id === id)) onCatalogUpdate(catalog.reports);
        }
      } catch (err) {
        if (active) setError(err.message);
      } finally {
        pending = false;
      }
    }
    load(daily && attempt > 0);
    const refresh = () => { if (!document.hidden) load(true); };
    let timer;
    if (daily) {
      timer = window.setInterval(refresh, DAILY_REPORT_POLL_MS);
      window.addEventListener("focus", refresh);
      document.addEventListener("visibilitychange", refresh);
    }
    return () => {
      active = false;
      window.clearInterval(timer);
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [strategyKey, id, daily, onCatalogUpdate, attempt]);

  const retry = () => { setError(""); setAttempt((n) => n + 1); };
  if (error && !report) return <LoadError message={error} retry={retry} />;
  if (!report) return <p className="bt-status" role="status">Loading saved report…</p>;
  if (daily) return <>
    {error && <p role="status" className="bt-status">Could not refresh. Showing the last loaded report.{" "}
      <button className="btn tiny" onClick={retry}>Try again</button></p>}
    <BacktestOverview report={report} strategyKey={strategyKey} />
  </>;
  if (report.kind === FULL_BACKTEST) return <FullBacktestOverview report={report} strategyKey={strategyKey} />;
  if (report.kind === "research") return <ResearchReport report={report} />;
  return <ReplayReport report={report} />;
}

function ReplayLibrary({ strategyKey, reports: initialReports }) {
  const [reports, setReports] = useState(initialReports);
  const [selectedId, setSelectedId] = useState(reports[0].id);
  const selected = reports.find((item) => item.id === selectedId);
  const dailyTitle = dailyTitles[selected.kind];
  return (
    <>
      <div className="bt-report-head">
        <div>
          <h2>{dailyTitle || (selected.kind === FULL_BACKTEST ? "Full backtest"
            : selected.kind === "research" ? "Research backtest" : "Historical replay")}</h2>
          {!dailyTitle && selected.kind !== FULL_BACKTEST && <p className="sd-card-meta">{displayDate(selected.start)} – {displayDate(selected.end)}</p>}
        </div>
        <label className="bt-report-select">
          Saved report
          <select value={selectedId} onChange={(e) => setSelectedId(e.target.value)}>
            {reports.map((item) => <option key={item.id} value={item.id}>{item.label}</option>)}
          </select>
        </label>
      </div>
      <Replay key={selectedId} strategyKey={strategyKey} id={selectedId} daily={Boolean(dailyTitle)} onCatalogUpdate={setReports} />
    </>
  );
}

// Older servers expose the last equity result but have no replay catalogue.
async function loadSaved(strategyKey) {
  let catalog;
  try {
    catalog = await api.backtestReports(strategyKey);
  } catch (error) {
    if (error.status !== 404) throw error;
    catalog = { reports: [], can_run: false, legacy: true };
  }
  if (!catalog.reports.length && (catalog.can_run || catalog.legacy)) {
    return { ...catalog, last: await api.backtestLast(strategyKey) };
  }
  return catalog;
}

function EquityBacktest({ catalog, strategyKey, strategyName }) {
  const [result, setResult] = useState(catalog.last);
  const [running, setRunning] = useState(false);
  const [message, setMessage] = useState("");

  async function runBacktest() {
    setRunning(true);
    setMessage("");
    try {
      const run = await api.backtest(strategyKey);
      if (run.data_available) setResult(run);
      else setMessage(run.note || "This run returned no results.");
    } catch (err) {
      setMessage(`Backtest failed. ${err.message}`);
    } finally {
      setRunning(false);
    }
  }

  return (
    <>
      <div className="bt-report-head">
        <h2>Saved backtest</h2>
        {catalog.can_run && (
          <button className="btn" onClick={runBacktest} disabled={running}>
            {running ? "Running…" : "Run backtest"}
          </button>
        )}
      </div>
      {message && <p className="bt-status" role="status">{message}</p>}
      {result?.data_available ? <SavedBacktest result={result} /> : (
        <p className="bt-status">{catalog.legacy
          ? "This server has no saved equity result and does not expose historical replay reports."
          : `No backtest results have been saved for ${strategyName} on this server.`}</p>
      )}
    </>
  );
}

export default function BacktestResults({ keyName, strategyName, overview = false }) {
  const [catalog, setCatalog] = useState(null);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let active = true;
    const request = overview ? api.backtestReports(keyName) : loadSaved(keyName);
    request
      .then((data) => { if (active) setCatalog(data); })
      .catch((err) => { if (active) setError(err.message); });
    return () => { active = false; };
  }, [keyName, overview, attempt]);

  let body;
  if (error) {
    body = <LoadError message={error} retry={() => { setError(""); setAttempt((n) => n + 1); }} />;
  } else if (!catalog) {
    body = <p className="bt-status" role="status">Loading saved backtests…</p>;
  } else if (overview) {
    // A daily backtest (SPY, QQQ) refreshes as new sessions are added; the saved full
    // backtest (XSP) is fixed, so it loads once.
    const daily = catalog.reports.find((report) => dailyTitles[report.kind]);
    const full = !daily && catalog.reports.find((report) => report.kind === FULL_BACKTEST);
    body = daily
      ? <Replay key={daily.id} strategyKey={keyName} id={daily.id} daily />
      : full
        ? <Replay key={full.id} strategyKey={keyName} id={full.id} />
        : <p className="bt-status">No daily backtest is available for {strategyName}.</p>;
  } else if (catalog.reports.length) {
    body = <ReplayLibrary strategyKey={keyName} reports={catalog.reports} />;
  } else {
    body = <EquityBacktest catalog={catalog} strategyKey={keyName} strategyName={strategyName} />;
  }
  return (
    <section className={overview ? "card" : "card bt-results"}
      aria-label={overview ? "Backtest performance" : `Backtest results for ${strategyName}`}>
      {body}
    </section>
  );
}
