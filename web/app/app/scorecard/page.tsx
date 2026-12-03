"use client";

import { useEffect, useState } from "react";

import { CalibrationChart } from "@/components/Charts";
import { ErrorNote, Skeleton } from "@/components/ui";
import {
  api,
  errorMessage,
  type ActiveModel,
  type Calibration,
  type HorizonMetrics,
  type PerformanceSummary,
  type VersionCount,
} from "@/lib/api";
import { date, pct } from "@/lib/format";

const HORIZONS = [7, 30, 90];
// Below this many scored forecasts, ten calibration groups hold a handful each and the
// chart says more about luck than about the model.
const MIN_RELIABLE = 100;

function versionLabel(v: VersionCount, activeVersion: string | null): string {
  if (v.method === "BASELINE") return "Rule baseline";
  // "lgbm-20261009135352" -> "Model of Oct 9": the date is what tells versions apart.
  const stamp = /(\d{4})(\d{2})(\d{2})\d*$/.exec(v.model_version);
  const when = stamp ? date(`${stamp[1]}-${stamp[2]}-${stamp[3]}`) : v.model_version;
  return `${v.model_version === activeVersion ? "Current model" : "Model"} · ${when}`;
}

export default function ScorecardPage() {
  const [summary, setSummary] = useState<PerformanceSummary | null>(null);
  const [versions, setVersions] = useState<VersionCount[]>([]);
  const [rows, setRows] = useState<HorizonMetrics[]>([]);
  const [model, setModel] = useState<ActiveModel | null>(null);
  const [scope, setScope] = useState<string | null>(null);
  const [horizon, setHorizon] = useState(30);
  const [calibration, setCalibration] = useState<Calibration | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.activeModel().then(setModel).catch(() => null);
  }, []);

  useEffect(() => {
    Promise.all([api.performanceSummary(scope), api.byHorizon(scope)])
      .then(([s, h]) => {
        setSummary(s);
        setRows(h.horizons);
        // The version list always comes from the unfiltered view, so it does not shrink
        // to one entry once a version is picked.
        if (scope === null) setVersions(s.versions);
      })
      .catch((err) => setError(errorMessage(err)));
  }, [scope]);

  useEffect(() => {
    setCalibration(null);
    api.calibration(horizon, scope).then(setCalibration).catch(() => null);
  }, [horizon, scope]);

  if (error) return <main className="page wrap"><ErrorNote>{error}</ErrorNote></main>;
  if (!summary) return <main className="page wrap" aria-busy="true"><Skeleton height="18rem" /></main>;

  const scored = summary.forecasts_evaluated;
  const counts = summary.scoring;
  const policy = summary.recommendation_policy.overall;
  const active = model?.active ?? null;
  const activeScored = active ? versions.find((v) => v.model_version === active.version)?.scored ?? 0 : null;
  const left = [
    counts.excluded_on_sale > 0 &&
      `${counts.excluded_on_sale} made while a sale was already running (a sure thing, so not scored as odds)`,
    counts.excluded_repeats > 0 && `${counts.excluded_repeats} repeat forecasts of the same game on the same day`,
    counts.awaiting_price_data > 0 &&
      `${counts.awaiting_price_data} whose window has closed but whose price history has not been re-read yet`,
  ].filter(Boolean) as string[];

  return (
    <main className="page wrap">
      <div className="page-head">
        <div>
          <h1 className="display h-lg">The scorecard</h1>
          <p className="body">Every forecast is kept as it was made and marked against what happened once its window closes.</p>
        </div>
        <p className="data muted">
          {summary.forecasts_total} forecasts made · {scored} scored so far
        </p>
      </div>

      <dl className="kv">
        <div>
          <dt>New forecasts come from</dt>
          <dd className="num" style={{ fontSize: "1.125rem" }}>{active ? `Trained model ${active.version}` : "The rule baseline"}</dd>
        </div>
        <div>
          <dt>{active ? "In use since" : "Why"}</dt>
          <dd className="num" style={{ fontSize: "1.125rem" }}>
            {active ? date(active.activated_at) : "No trained model is active"}
          </dd>
        </div>
        <div>
          <dt>Call rules</dt>
          <dd className="num" style={{ fontSize: "1.125rem" }}>{model?.ruleset_version ?? "—"}</dd>
        </div>
      </dl>

      {versions.length > 0 ? (
        <div className="stack" style={{ gap: "0.5rem" }}>
          <p className="data muted">Showing</p>
          <div className="seg seg-wrap" role="group" aria-label="Which forecasts to score">
            <button type="button" aria-pressed={scope === null} onClick={() => setScope(null)}>
              All sources · {versions.reduce((sum, v) => sum + v.scored, 0)}
            </button>
            {versions.map((v) => (
              <button
                key={v.model_version}
                type="button"
                title={v.model_version}
                aria-pressed={scope === v.model_version}
                onClick={() => setScope(v.model_version)}
              >
                {versionLabel(v, active?.version ?? null)} · {v.scored}
              </button>
            ))}
          </div>
          {active && activeScored === 0 ? (
            <p className="data muted">
              The current model has no scored forecasts yet. Its first seven-day windows close a week after it went live.
            </p>
          ) : null}
        </div>
      ) : null}

      {left.length > 0 ? (
        <p className="body muted" style={{ marginTop: "1rem" }}>
          Not counted: {left.join(" · ")}.
        </p>
      ) : null}

      {scored === 0 ? (
        <div className="empty">
          <p className="h-sm">Nothing to score yet</p>
          <p className="body">
            A forecast can only be marked once its shortest window, seven days, has passed and the price history for that
            week has been read. Nothing here is filled in with made-up numbers in the meantime.
          </p>
        </div>
      ) : (
        <>
          <section className="split flip" aria-labelledby="cal-title">
            <div className="stack">
              <h2 id="cal-title" className="display h-md">Did the odds hold up?</h2>
              <p className="body">
                When we said a sale had a 70% chance, did it happen about seven times in ten? Squares on the blue diagonal
                mean yes. Bigger squares hold more forecasts, and each bar shows the range the true rate plausibly sits in
                given how few forecasts that square holds.
              </p>
              <div className="seg" role="group" aria-label="Forecast window">
                {HORIZONS.map((h) => (
                  <button key={h} type="button" aria-pressed={horizon === h} onClick={() => setHorizon(h)}>{h} days</button>
                ))}
              </div>
              <p className="data muted">{calibration?.n ?? 0} scored forecasts for this window</p>
              {calibration && calibration.n > 0 && calibration.n < MIN_RELIABLE ? (
                <p className="body">
                  <strong>Too early to judge.</strong> With {calibration.n} forecasts spread over up to ten groups, a few
                  outcomes either way move a square a long way. Read the bars, not the squares: a bar that crosses the
                  diagonal is consistent with honest odds.
                </p>
              ) : null}
            </div>
            <div style={{ maxWidth: "32rem" }}>
              {calibration && calibration.bins.length > 0 ? (
                <CalibrationChart bins={calibration.bins} />
              ) : (
                <div className="empty"><p className="body">No scored forecasts for the {horizon}-day window yet.</p></div>
              )}
            </div>
          </section>

          <section className="module" aria-labelledby="horizon-title">
            <div className="module-head">
              <h2 id="horizon-title" className="h-sm">By forecast window</h2>
              <span className="data muted">Lower error is better</span>
            </div>
            <div className="module-body scroll-x">
              <table className="table">
                <thead>
                  <tr>
                    <th>Window</th>
                    <th>Scored</th>
                    <th>Sales happened</th>
                    <th title="Brier score: average squared gap between the forecast chance and what happened. 0 is perfect, 0.25 is a coin flip.">Miss score</th>
                    <th title="Expected calibration error: how far stated chances were from observed rates, on average.">Odds off by</th>
                    <th title="ROC-AUC: how well higher forecasts separate sales from non-sales. 0.5 is chance, 1 is perfect.">Ranking</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.map((r) => (
                    <tr key={r.horizon_days}>
                      <td>{r.horizon_days} days</td>
                      <td>{r.n}{r.n > 0 && r.n < MIN_RELIABLE ? " *" : ""}</td>
                      <td>{r.positive_rate != null ? pct(r.positive_rate) : "—"}</td>
                      <td>{r.brier != null ? r.brier.toFixed(3) : "—"}</td>
                      <td>{r.ece != null ? pct(r.ece, 1) : "—"}</td>
                      <td>{r.roc_auc != null ? r.roc_auc.toFixed(2) : "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <p className="data muted" style={{ marginTop: "0.75rem" }}>
                Miss score 0 is perfect and 0.25 is a coin flip · ranking 0.5 is chance and 1 is perfect
                {rows.some((r) => r.n > 0 && r.n < MIN_RELIABLE) ? ` · * fewer than ${MIN_RELIABLE} scored, so treat as rough` : ""}
              </p>
            </div>
          </section>

          {policy && policy.n > 0 ? (
            <section aria-labelledby="calls-title">
              <h2 id="calls-title" className="display h-md" style={{ marginBottom: "0.75rem" }}>How the calls turned out</h2>
              <dl className="kv">
                <div>
                  <dt>Calls scored (30 days)</dt>
                  <dd className="num">{policy.n}</dd>
                </div>
                <div>
                  <dt>Wait, then it got cheaper</dt>
                  <dd className="num">{policy.wait_followed_by_lower_price_rate != null ? pct(policy.wait_followed_by_lower_price_rate) : "—"}</dd>
                </div>
                <div>
                  <dt>Buy, then it dropped 10%+</dt>
                  <dd className="num">{policy.buy_regret_rate != null ? pct(policy.buy_regret_rate) : "—"}</dd>
                </div>
                <div>
                  <dt>Buy / wait / neutral</dt>
                  <dd className="num">{policy.counts.BUY ?? 0} / {policy.counts.WAIT ?? 0} / {policy.counts.NEUTRAL ?? 0}</dd>
                </div>
              </dl>
            </section>
          ) : null}
        </>
      )}

      <p className="attribution">{summary.disclaimer}</p>
    </main>
  );
}
