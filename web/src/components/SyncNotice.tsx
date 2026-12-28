import type { ServiceStatus } from "../types";
import { Link } from "../router";
import { pollReasonText } from "../features/polling/reasons";

export function syncReasons(status: ServiceStatus | null): string[] {
  const polling = status?.polling;
  if (!status || !polling || status.mode === "test"
    || polling.reason === "test_mode") return [];
  const reasons = [];
  if (polling.gaps.length) {
    const count = polling.gaps.length;
    reasons.push(`${count} ${count === 1 ? "gap may be" : "gaps may be"} missing articles.`);
  }
  if (polling.last?.outcome === "skipped") {
    reasons.push(`The last sync was skipped: ${pollReasonText(polling.last.reason)}.`);
  }
  if (status.model_enabled && status.model_state === "unavailable"
    && !(polling.last?.outcome === "skipped"
      && polling.last.reason === "model_unavailable")) {
    reasons.push("The model is unavailable.");
  }
  if (polling.auto_audit_pause_reason === "repeated_run_failures") {
    reasons.push("Automatic audits switched themselves off after three failed "
      + "audits in a row.");
  }
  return reasons;
}

export function SyncNotice({ status }: { status: ServiceStatus | null }) {
  const reasons = syncReasons(status);
  if (!reasons.length) return null;
  return <aside className="sync-notice" aria-label="Archive sync attention">
    <strong>Archive sync needs attention.</strong>
    <span>{reasons.join(" ")}</span>
    <Link href="/settings#polling">Open sync settings</Link>
  </aside>;
}
