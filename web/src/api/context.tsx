import {
  createContext,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { errorMessage, requestStatus } from "./client";
import type { ArticleList, RunSummary, ServiceStatus } from "../types";

export type RunsResponse = {
  items: RunSummary[]; total: number; needs_human_check_count: number;
};

export const ApiContext = createContext<{
  token: string;
  setToken: (value: string) => void;
  status: ServiceStatus | null;
  serviceError: string;
  lastStatusSuccessAt: number | null;
  epoch: number;
  runsCache: Map<string, RunsResponse>;
  articlesCache: Map<string, ArticleList>;
  articlesLedgerEpoch: { current: { token: string; epoch: number } };
  ledgerEpoch: { current: { token: string; epoch: number } };
  retryStatus: () => void;
} | null>(null);

export function ApiProvider({ children }: { children: ReactNode }) {
  const [token, updateToken] = useState("");
  const [status, setStatus] = useState<ServiceStatus | null>(null);
  const [serviceError, setServiceError] = useState("");
  const [lastStatusSuccessAt, setLastStatusSuccessAt] = useState<number | null>(null);
  const [epoch, setEpoch] = useState(0);
  const runsCache = useMemo(() => new Map<string, RunsResponse>(), [token, epoch]);
  const articlesCache = useMemo(
    () => new Map<string, ArticleList>(), [token, epoch],
  );
  const articlesLedgerEpoch = useRef({ token, epoch });
  // Remember the last ledger epoch even when a different route is mounted.
  const ledgerEpoch = useRef({ token, epoch });
  const [retry, setRetry] = useState(0);
  // Keep the last observed mode through an outage to detect a service swap on recovery.
  const mode = useRef<ServiceStatus["mode"] | null>(null);
  const setToken = useCallback((value: string) => {
    updateToken(value);
    setStatus(null);
    setLastStatusSuccessAt(null);
    setEpoch((n) => n + 1);
  }, []);
  const retryStatus = useCallback(() => setRetry((n) => n + 1), []);

  useEffect(() => {
    let controller: AbortController | null = null;
    let timer: number | undefined;
    let stopped = false;
    // The next read starts 5 s after this one settles, so a slow status
    // answer (it probes the model server) is never aborted by the next poll.
    async function load() {
      controller?.abort();
      const current = new AbortController();
      controller = current;
      try {
        const service = await requestStatus(token, current.signal);
        if (current.signal.aborted) return;
        if (mode.current && mode.current !== service.mode) {
          setEpoch((n) => n + 1);
        }
        mode.current = service.mode;
        setStatus(service);
        setLastStatusSuccessAt(Date.now());
        setServiceError("");
      } catch (error) {
        if (!current.signal.aborted) {
          setStatus(null);
          setServiceError(errorMessage(error));
        }
      }
      if (!stopped && !current.signal.aborted) {
        timer = window.setTimeout(() => void load(), 5000);
      }
    }
    void load();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
      controller?.abort();
    };
  }, [token, retry]);

  return (
    <ApiContext
      value={{
        token,
        setToken,
        status,
        serviceError,
        lastStatusSuccessAt,
        epoch,
        runsCache,
        articlesCache,
        articlesLedgerEpoch,
        ledgerEpoch,
        retryStatus,
      }}
    >
      {children}
    </ApiContext>
  );
}
