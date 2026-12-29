import { useEffect, useState } from "react";
import { useServiceStatus } from "../api/hooks";

export function staleStatusMinutes(lastSuccess: number | null, now: number) {
  if (lastSuccess === null || now - lastSuccess <= 120_000) return null;
  return Math.floor((now - lastSuccess) / 60_000);
}

export function StatusFreshness() {
  const { lastStatusSuccessAt, error } = useServiceStatus();
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    let timer: number;
    const tick = () => {
      setNow(Date.now());
      timer = window.setTimeout(tick, 30_000);
    };
    tick();
    return () => window.clearTimeout(timer);
  }, []);
  const minutes = staleStatusMinutes(lastStatusSuccessAt, now);
  const hint = lastStatusSuccessAt === null && error
    ? "Status could not be read. Trying again."
    : minutes === null ? null : `Status not updated for ${minutes} min.`;
  return hint && <span className="status-freshness" role="status">{hint}</span>;
}
