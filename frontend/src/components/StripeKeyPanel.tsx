import { useEffect, useState } from "react";

import { stripeKeyApi, sweepApi, type StripeKeyResult } from "../api/client";

const OWNER_ONLY = "Only the portfolio owner";

export default function StripeKeyPanel() {
  const [hidden, setHidden] = useState(false);
  const [newKey, setNewKey] = useState("");
  const [saasKey, setSaasKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<StripeKeyResult | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    sweepApi.findings().catch((err) => {
      if (err instanceof Error && err.message.startsWith(OWNER_ONLY)) setHidden(true);
    });
  }, []);

  async function submit(dryRun: boolean) {
    if (!dryRun && !window.confirm("Replace the Stripe key in every app's vault and Railway service, and restart them?")) return;
    setBusy(true);
    setError("");
    try {
      const data = await stripeKeyApi.rotate(newKey, saasKey, dryRun);
      setResult(data);
      if (!dryRun) {
        setNewKey("");
        setSaasKey("");
      }
    } catch (err) {
      setResult(null);
      setError(err instanceof Error ? err.message : "Could not replace the key");
    } finally {
      setBusy(false);
    }
  }

  if (hidden) return null;

  return (
    <section className="card" aria-label="Replace Stripe key">
      <div className="card-header-row">
        <div>
          <h2>Replace Stripe key</h2>
          <p className="muted">
            If Stripe rolled your secret key, paste the new one here once. The Studio checks it with Stripe, then updates
            every app's vault and Railway service and restarts them. It is never shown again or written to a log.
          </p>
        </div>
      </div>

      <div className="form-grid">
        <label>
          New live secret key (sk_live_…)
          <input
            type="password"
            autoComplete="off"
            value={newKey}
            onChange={(event) => setNewKey(event.target.value)}
            placeholder="sk_live_…"
          />
        </label>
        <label>
          Studio billing key, optional (rk_live_…)
          <input
            type="password"
            autoComplete="off"
            value={saasKey}
            onChange={(event) => setSaasKey(event.target.value)}
            placeholder="Only if the Studio's own billing key also expired"
          />
        </label>
      </div>
      <div className="card-header-row">
        <button type="button" className="btn btn-secondary" disabled={busy || !newKey.trim()} onClick={() => submit(true)}>
          Preview changes
        </button>
        <button type="button" className="btn btn-primary" disabled={busy || !newKey.trim()} onClick={() => submit(false)}>
          {busy ? "Working…" : "Replace everywhere"}
        </button>
      </div>

      {error && <div className="alert alert-error" role="alert">{error}</div>}

      {result && (
        <>
          <p className={result.needAttention.length ? "text-warning" : "text-success"} role="status">
            {result.dryRun ? "Preview only, nothing changed. " : `${result.updated} app(s) updated. `}
            {result.needAttention.length ? `Needs attention: ${result.needAttention.join(", ")}.` : "No problems."}
          </p>
          {result.stillExpired.length > 0 && (
            <p className="muted">Still expired (give a billing key above to replace): {result.stillExpired.join("; ")}</p>
          )}
          <ul className="audit-list">
            {result.results.map((row) => (
              <li key={row.project}>
                <strong>{row.project}</strong>
                <span>{row.railwayVariables.length ? `Railway: ${row.railwayVariables.join(", ")}` : "No Railway variable to change"}</span>
                {!result.dryRun && <span className="muted">{row.redeployed ? "restarted" : "not restarted"}</span>}
                {row.error && <span className="badge badge-warn">{row.error}</span>}
              </li>
            ))}
          </ul>
          {!result.dryRun && (
            <p className="muted">Apps are restarting. Run a Full check below in a few minutes to confirm everything passes.</p>
          )}
        </>
      )}
    </section>
  );
}
