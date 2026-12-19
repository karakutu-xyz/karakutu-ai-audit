import { useEffect, useState } from "react";
import { useServiceStatus } from "../api/hooks";

export function staleStatusMinutes(lastSuccess: number | null, now: number) {
  if (lastSuccess === null || now - lastSuccess <= 120_000) return null;
  return Math.floor((now - lastSuccess) / 60_000);
}

export function StatusFreshness() {
  const { lastStatusSuccessAt } = useServiceStatus();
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
  return minutes === null ? null : <span className="status-freshness" role="status">
    Status not updated for {minutes} min.
  </span>;
}
