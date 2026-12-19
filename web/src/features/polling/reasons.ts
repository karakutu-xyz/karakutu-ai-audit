import type { ArchiveState, PollHistoryReason } from "../../types";

export const archiveLabels: Record<ArchiveState, string> = {
  disabled: "Disabled · classification catalog and related-removal evidence unavailable",
  unchecked: "Not checked yet",
  ok: "OK",
  wallet_missing: "Archive wallet not found",
  wallet_unreadable: "Archive wallet cannot be read",
  auth_unavailable: "Archive sign-in failed",
  unreachable: "Archive unreachable",
  rejected: "Archive refused the request",
};

export const pollReasons: Record<PollHistoryReason, string> = {
  ...archiveLabels,
  archive_error: "Archive read failed",
  archive_incomplete: "Archive listing incomplete (legacy)",
  unknown_reason: "Unknown saved reason",
  archive_page_failed: "Archive page read failed",
  archive_page_malformed: "Archive page malformed",
  archive_changed: "Archive address changed",
  archive_tabs_changed: "Archive tabs changed",
  archive_total_mismatch: "Archive listing incomplete",
  archive_page_cap: "Archive page limit reached",
  poll_error: "Polling failed",
  import_in_progress: "Import in progress",
  queue_paused: "Queue paused",
  model_disabled: "Model disabled",
  model_unavailable: "Model not reachable",
  shutdown: "Service shutdown",
};

export function pollReasonText(reason: PollHistoryReason | null) {
  if (!reason) return "no reason recorded";
  if (reason === "model_unavailable") return "model unavailable";
  return pollReasons[reason].toLowerCase();
}
