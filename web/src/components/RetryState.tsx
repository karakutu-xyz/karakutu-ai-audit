import type { ReactNode } from "react";
import { date } from "../format";
import type { ArticleRetry, ServiceStatus } from "../types";

const AUDITS_OFF =
  "Automatic audits are off, so this retry waits until they are turned on.";

const auditsOff = (status: ServiceStatus) => !status.polling.enabled
  || !status.polling.polling_enabled || !status.polling.auto_audit_enabled;

function RetryLine({ retry, children }: { retry: ArticleRetry; children: ReactNode }) {
  return <span className="retry-state">
    No verdict · retry {children}{" "}
    <span className="retry-attempt">
      (attempt {retry.attempts + 1} of {retry.max_attempts})
    </span>
  </span>;
}

export function RetryState({ retry }: { retry: ArticleRetry }) {
  if (retry.state === "exhausted") {
    return <span className="chip verdict-failure">Failed after retries</span>;
  }
  const at = retry.next_retry_at;
  const due = at !== null && new Date(at).getTime() <= Date.now();
  return <RetryLine retry={retry}>
    {at ? <>
      {due ? "due since" : "at"}{" "}
      <time dateTime={at}>{date(at)}</time>
    </> : "scheduled"}
  </RetryLine>;
}

/** A ledger row has no room for RetryNote, so it gives a time only while automatic
 *  audits are known to be on. */
export function RetryRowState({ retry, status }: {
  retry: ArticleRetry;
  status: ServiceStatus | null;
}) {
  if (retry.state === "exhausted" || (status && !auditsOff(status))) {
    return <RetryState retry={retry} />;
  }
  return <RetryLine retry={retry}>
    {status ? "waits, automatic audits are off" : "scheduled"}
  </RetryLine>;
}

export function RetryNote({ retry, reason, status }: {
  retry: ArticleRetry;
  reason?: string | null;
  status: ServiceStatus | null | undefined;
}) {
  if (retry.state === "exhausted") {
    return <p className="findings">
      All {retry.attempts} automatic attempts failed.{reason ? ` ${reason}` : ""}
    </p>;
  }
  return status && auditsOff(status) ? <p className="help">{AUDITS_OFF}</p> : null;
}

/** A run page's error while its retry is, or may be, scheduled. It never asks for a
 *  new run, which would stop the schedule. A null status says nothing about a retry. */
export function RetryBanner({ code, hasSteps, status }: {
  code?: string | null;
  hasSteps: boolean;
  status: ServiceStatus | null | undefined;
}) {
  return <div className="retry-banner" role="status">
    <p>
      The audit could not be completed{code ? ` (${code})` : ""}.{" "}
      {status && `${auditsOff(status) ? AUDITS_OFF : "It is retried automatically."} `}
      {hasSteps && "Inspect the step records for details."}
    </p>
  </div>;
}
