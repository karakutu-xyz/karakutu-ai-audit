import { articleDate } from "../format";
import { Link } from "../router";
import type { EarlierAlert } from "../types";

const reasons: Record<string, string> = {
  POSSIBLE_CENSORSHIP: "Possible censorship",
  INCONCLUSIVE: "No copy found and nothing ruled it out",
  SOURCE_DEAD: "The source the article cites no longer answers",
  RELATED_REMOVALS: "Related articles disappeared at the same time",
};

export function personReason(code: string) {
  return Object.hasOwn(reasons, code)
    ? reasons[code] : code.toLowerCase().replaceAll("_", " ");
}

export function NeedsPerson({ item, earlier = false }: {
  item: { needs_human_check: boolean; needs_human_check_reasons: string[] };
  /** The reasons come from an audit before the latest run. */
  earlier?: boolean;
}) {
  if (!item.needs_human_check) return null;
  return <div className="needs-person">
    <span className="needs-person-dot" aria-hidden="true" />
    <span>Needs a person<span className="needs-person-reasons">
      {item.needs_human_check_reasons.length > 0
        && ` · ${earlier ? "From an earlier audit: " : ""}${
          item.needs_human_check_reasons.map(personReason).join("; ")}`}
    </span></span>
  </div>;
}

export function NeedsPersonFilter({ value, count, onChange }: {
  value: string;
  /** Undefined until the ledger has loaded: an unknown count is not zero. */
  count: number | undefined;
  onChange: (value: string) => void;
}) {
  return <label>
    Needs a person{count === undefined ? "" : ` (${count})`}
    <select value={value} onChange={(event) => onChange(event.target.value)}>
      <option value="">All</option>
      <option value="true">Needs a person</option>
      <option value="false">No alert</option>
    </select>
  </label>;
}

export function ExperimentalResult({ workflowId }: { workflowId: string }) {
  return <p className="experimental-result">
    Experimental result · workflow <span className="mono">{workflowId}</span>
  </p>;
}

export function PersonCallout() {
  return <div className="person-callout">
    <strong>A person needs to check this.</strong>
    <div>Record your judgment in Human review.</div>
  </div>;
}

export function EarlierAudit({ alert }: { alert: EarlierAlert }) {
  return <div className="person-callout">
    <strong>An earlier audit still needs a person.</strong>
    <div>{alert.reasons.map(personReason).join("; ")}.</div>
    <div><Link href={`/runs/${encodeURIComponent(alert.run_id)}`}>
      Open the audit of {articleDate(alert.created_at)}
    </Link> and record your judgment there.</div>
  </div>;
}
