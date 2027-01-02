import type { Step } from "../../types";
import { containment, humanize, percentDown } from "../../format";

function pageState(status: number) {
  return status === 200 ? "opens" : [404, 410].includes(status)
    ? `gone (HTTP ${status})` : `answers HTTP ${status}`;
}

export function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : {};
}

export function externalUrl(value: unknown): string | undefined {
  if (typeof value !== "string") return;
  try {
    const url = new URL(value);
    if (["http:", "https:"].includes(url.protocol)) return url.href;
  } catch { /* Historical malformed URLs remain plain text. */ }
}

export interface EvidenceLine {
  text: string;
  url?: string;
  quote?: string;
}

function items(value: unknown) {
  return Array.isArray(value) ? value : [];
}

// The fetch layer's reasons have fixed forms. Only those are shown: runs saved before the
// fixed non-HTML wording stored the response's own content type, which is upstream text.
const FETCH_REASONS = [
  /^HTTP \d{3}( \(blocked\/erroring, not gone\))?$/,
  /^[A-Za-z][A-Za-z0-9_]{0,59} \(unreachable, not provably gone\)$/,
  /^not HTML \((PDF|image|video|audio|another content type)\)$/,
  /^200 but only \d{1,9} chars of prose$/,
  /^refused: (not a public http\(s\) address|redirected to a non-public address|resolves to a non-public address)$/,
  /^non-article URL \(PDF\/image\/archive\), not a news page$/,
];

export function fetchReason(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  if (FETCH_REASONS.some((pattern) => pattern.test(value))) return value;
  return value.startsWith("not HTML (") ? "not HTML" : undefined;
}

// Only recognized stored fields are projected; arbitrary record text is not scanned.
export function evidenceSummary(step: Step): EvidenceLine[] {
  const lines: EvidenceLine[] = [];
  // One line per page and prefix: the fetch trace and a step's candidate list can both name
  // a page (older runs keep the reason only in the trace), so their fields are merged.
  const pages = new Map<string, { line: EvidenceLine; host: string; prefix: string;
    status?: number; measured?: string; reason?: string }>();
  function page(value: unknown, prefix = "") {
    const item = typeof value === "string" ? { url: value } : record(value);
    const url = externalUrl(item.url);
    if (!url) return;
    const key = `${prefix}\u0000${url}`;
    let entry = pages.get(key);
    if (!entry) {
      entry = { line: { url, text: "" }, host: new URL(url).host, prefix };
      pages.set(key, entry);
      lines.push(entry.line);
    }
    if (entry.status === undefined && typeof item.status === "number") entry.status = item.status;
    entry.measured ??= containment(item.old_in_new) || undefined;
    entry.reason ??= fetchReason(item.reason);
    const status = entry.status === undefined ? "" : ` · ${pageState(entry.status)}`;
    // Why a page could not be read, unless it only repeats the HTTP status.
    const reason = entry.reason && !(status && entry.reason.startsWith(`HTTP ${entry.status}`))
      ? ` · ${entry.reason}` : "";
    entry.line.text = `${entry.prefix}${entry.host}${status}${
      entry.measured ? ` · ${entry.measured}` : ""}${reason}`;
  }
  const details = record(record(step.output).details);
  for (const event of step.evidence ?? []) {
    if (event.error_type) continue;
    if (event.type === "probe_removed_url") page(event.output);
    if (event.type === "fetch_candidates") {
      const output = record(event.output);
      for (const kind of ["live", "dead", "unreadable"]) {
        for (const item of items(output[kind])) page(item);
      }
    }
  }
  if (step.name === "similarity") {
    for (const candidate of items(details.candidates)) page(candidate);
  } else if (step.name === "archive_search") {
    const notice = record(details.notice);
    if (typeof notice.quote === "string") {
      lines.push({ text: `Saved block notice · ${notice.check_date ?? "date unknown"}`,
        quote: notice.quote });
    }
    for (const [kind, label] of [["reports", "Quotes the headline"],
      ["copies", "Copy at another outlet"]]) {
      for (const value of items(details[kind])) {
        const item = record(value);
        const parts = [label, item.title, item.newspaper, item.publish_date];
        if (kind === "copies" && typeof item.shared_words === "number") {
          parts.push(`${percentDown(item.shared_words)} of the article's distinctive words`);
        }
        if (kind === "copies" && item.online_at_last_check === true) {
          parts.push("online at the archive's last check");
        }
        lines.push({ text: parts.filter(Boolean).join(" · "), url: externalUrl(item.url) });
      }
    }
    for (const [key, label] of [["searches_failed", "Failed searches"],
      ["copies_unread", "Copy texts could not be read"],
      ["reports_unread", "Report texts could not be read"]]) {
      if (typeof details[key] === "number" && details[key] > 0) {
        lines.push({ text: `${label}: ${details[key]}` });
      }
    }
  } else if (step.name === "source") {
    if (typeof details.attribution_quote === "string" && details.attribution_quote) {
      lines.push({ text: "Attribution quote", quote: details.attribution_quote });
    }
    const measured = containment(details.self_containment);
    // After forwarding, the measured page is the new address, not the original.
    const forwarded = externalUrl(details.relocated_to);
    if (measured) lines.push(forwarded ? { text: `New address · ${measured}`, url: forwarded }
      : { text: `Original article · ${measured}` });
    const sourceMeasured = containment(details.source_containment);
    if (sourceMeasured) lines.push({ text: `Cited source · ${sourceMeasured}` });
    page(details.dead_source, "Cited source · ");
  } else if (step.name === "web_search") {
    for (const match of items(details.matches)) page(match, "Story match · ");
    if (typeof details.search_queries === "number" && details.search_queries > 0 &&
        details.search_queries_failed === details.search_queries) {
      lines.push({ text: "Web search failed; the web was not searched." });
    }
    const counts = [["search_queries", "searches"], ["search_queries_failed", "failed"],
      ["web_hits", "search hits"], ["live_pages_read", "pages read"],
      ["unreadable_count", "pages could not be read"],
    ].filter(([key]) => typeof details[key] === "number" && details[key] > 0)
      .map(([key, label]) => `${label}: ${details[key]}`).join(" · ");
    if (counts) lines.push({ text: counts.charAt(0).toUpperCase() + counts.slice(1) });
    const measured = containment(details.old_in_new);
    if (measured) lines.push({ text: `Moved copy · ${measured}` });
  } else if (step.name === "related_removals") {
    for (const value of items(details.members)) {
      const member = record(value);
      const text = [member.title, member.newspaper]
        .filter((part) => typeof part === "string" && part).join(" · ");
      if (text) lines.push({ text, url: externalUrl(member.url) });
    }
    const publishers = Object.keys(record(details.publishers));
    if (publishers.length) {
      lines.push({ text: `${publishers.length} publishers · ${publishers.join(", ")}` });
    }
  } else if (!["classification", "relevance"].includes(step.name)) {
    // Any other step: its plain numbers and yes/no answers, never its stored texts.
    for (const [key, value] of Object.entries(details)) {
      if (typeof value === "number") lines.push({ text: `${humanize(key)}: ${value}` });
      if (typeof value === "boolean") {
        lines.push({ text: `${humanize(key)}: ${value ? "yes" : "no"}` });
      }
    }
  }
  // A page named with its role ("Cited source") needs no second line without it.
  const named = new Set(lines.filter((line) => line.text.includes("Cited source · "))
    .map((line) => line.url));
  const unique = lines.filter((line) => !line.url || !named.has(line.url)
    || line.text.startsWith("Cited source"));
  return unique.filter((line, index) => unique.findIndex((other) =>
    other.text === line.text && other.url === line.url && other.quote === line.quote,
  ) === index);
}

export function originalIsDead(step: Step | undefined, original: string) {
  // A failed probe or a dead cited source says nothing about the original URL.
  return step?.evidence?.some((event) => {
    if (event.type !== "probe_removed_url" || event.error_type) return false;
    const output = record(event.output);
    return externalUrl(output.url) === externalUrl(original) &&
      !!externalUrl(original) && [404, 410].includes(Number(output.status));
  }) ?? false;
}
