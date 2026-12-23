import { date } from "../format";
import type { ArticleRetry, ServiceStatus } from "../types";

export function RetryState({ retry }: { retry: ArticleRetry }) {
  if (retry.state === "exhausted") {
    return <span className="chip verdict-failure">Failed after retries</span>;
  }
  const at = retry.next_retry_at;
  const due = at !== null && new Date(at).getTime() <= Date.now();
  return <span className="retry-state">
    No verdict · retry {at ? <>
      {due ? "due since" : "at"}{" "}
      <time dateTime={at}>{date(at)}</time>
    </> : "scheduled"}{" "}
    <span className="retry-attempt">
      (attempt {retry.attempts + 1} of {retry.max_attempts})
    </span>
  </span>;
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
  if (status && (!status.polling.enabled || !status.polling.polling_enabled
    || !status.polling.auto_audit_enabled)) {
    return <p className="help">
      Automatic audits are off, so this retry waits until they are turned on.
    </p>;
  }
  return null;
}
