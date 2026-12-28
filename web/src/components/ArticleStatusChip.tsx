import type { ArticleStatus } from "../types";

export const articleStatuses: Record<ArticleStatus, string> = {
  not_audited: "Not audited",
  in_progress: "In progress",
  audited: "Audited",
  failed: "Failed",
  cancelled: "Stopped",
};

export function ArticleStatusChip({ status, retrying = false }: {
  status: ArticleStatus; retrying?: boolean;
}) {
  const tone = status === "failed" && !retrying ? "verdict-failure" : "status-chip";
  return (
    <span className={`chip ${tone}`}>
      {articleStatuses[status]}
    </span>
  );
}
