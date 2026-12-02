import { useEffect, useState } from "react";

import { sweepApi, type SweepFinding } from "../api/client";

const OWNER_ONLY = "Only the portfolio owner";

function describeRepair(finding: SweepFinding): string {
  const last = [...finding.repairLog].reverse().find((entry) => entry.repairs?.length);
  const names = (last?.repairs ?? []).map((repair) => repair.repair.replaceAll("_", " "));
  return names.length ? `Repaired automatically: ${names.join(", ")}` : "Resolved";
}

export default function SweepPanel() {
  const [active, setActive] = useState<SweepFinding[]>([]);
  const [resolved, setResolved] = useState<SweepFinding[]>([]);
  const [hidden, setHidden] = useState(false);
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");

  async function load() {
    try {
      const data = await sweepApi.findings();
      setActive(data.active);
      setResolved(data.recentlyResolved);
    } catch (err) {
      const message = err instanceof Error ? err.message : "Could not load sweep findings";
      if (message.startsWith(OWNER_ONLY)) setHidden(true);
      else setError(message);
    }
  }

  useEffect(() => {
    load();
  }, []);

  async function runSweep(deep = false) {
    setBusy(true);
    setError("");
    setNotice("");
    const skipped: string[] = [];
    try {
      setProgress("Comparing the domain's app list with the catalog…");
      await sweepApi.run("discover");
      const { slugs } = (await sweepApi.run("plan")) as { slugs: string[] };
      for (const [index, slug] of slugs.entries()) {
        setProgress(`${deep ? "Full check of" : "Checking"} ${slug} (${index + 1}/${slugs.length})…`);
        try {
          await sweepApi.run(deep ? "deep" : "app", slug);
        } catch {
          skipped.push(slug);
        }
      }
      if (skipped.length) setNotice(`Could not check: ${skipped.join(", ")}`);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Sweep failed");
    } finally {
      setProgress("");
      setBusy(false);
    }
  }

  async function approve(finding: SweepFinding) {
    if (!window.confirm(`Run "${finding.proposedAction.replaceAll("_", " ")}" for ${finding.appName}?`)) return;
    setError("");
    try {
      const result = await sweepApi.approve(finding.id);
      setNotice(result.detail);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Action failed");
    }
    await load();
  }

  async function dismiss(finding: SweepFinding) {
    setError("");
    try {
      await sweepApi.dismiss(finding.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Dismiss failed");
    }
    await load();
  }

  if (hidden) return null;

  return (
    <section className="card" aria-label="Portfolio sweep">
      <div className="card-header-row">
        <div>
          <h2>Portfolio sweep</h2>
          <p className="muted">
            Checks every app on your domain when you press the button. Nothing runs in the background, and anything it
            cannot fix safely waits here for your approval.
          </p>
        </div>
        <div className="card-header-row">
          <button type="button" className="btn btn-secondary" onClick={() => runSweep(false)} disabled={busy}>
            {busy ? "Sweeping…" : "Run sweep now"}
          </button>
          <button type="button" className="btn btn-secondary" onClick={() => runSweep(true)} disabled={busy} title="Runs the full readiness check, including Stripe, for every app">
            Full check
          </button>
        </div>
      </div>

      {progress && <p className="muted" role="status">{progress}</p>}
      {notice && <p className="muted" role="status">{notice}</p>}
      {error && <div className="alert alert-error" role="alert">{error}</div>}

      {active.length === 0 ? (
        <p className="text-success">No open problems from the last sweep.</p>
      ) : (
        <ul className="audit-list">
          {active.map((finding) => (
            <li key={finding.id}>
              <strong>{finding.appName}</strong>
              <span>{finding.checkId.replaceAll("_", " ")}</span>
              <span className="muted">{finding.message}</span>
              <span className={`badge ${finding.status === "needs_approval" ? "badge-warn" : "badge-ok"}`}>
                {finding.status === "needs_approval" ? "Needs approval" : "Needs attention"}
              </span>
              <span className="muted">
                Seen in {finding.occurrences} sweep{finding.occurrences === 1 ? "" : "s"} since{" "}
                {new Date(finding.firstSeen).toLocaleDateString()}
              </span>
              {finding.status === "needs_approval" && (
                <button type="button" className="btn btn-secondary" onClick={() => approve(finding)}>
                  Approve {finding.proposedAction.replaceAll("_", " ")}
                </button>
              )}
              <button type="button" className="btn btn-secondary" onClick={() => dismiss(finding)}>
                Dismiss
              </button>
            </li>
          ))}
        </ul>
      )}

      {resolved.length > 0 && (
        <>
          <h3>Resolved in the last 7 days</h3>
          <ul className="audit-list">
            {resolved.map((finding) => (
              <li key={finding.id}>
                <strong>{finding.appName}</strong>
                <span>{finding.checkId.replaceAll("_", " ")}</span>
                <span className="muted">{describeRepair(finding)}</span>
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}
