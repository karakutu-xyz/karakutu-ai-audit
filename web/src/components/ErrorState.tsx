import type { ReactNode } from "react";
import { Link } from "../router";

export function ErrorState({
  message,
  onRetry,
  children,
}: {
  message: string;
  onRetry?: () => void;
  children?: ReactNode;
}) {
  return (
    <div className="error-box" role="alert">
      <p>{message}</p>
      {children}
      {message.includes("API token") && (
        <Link href="/settings">Open Settings to add an API token</Link>
      )}
      {onRetry && (
        <button className="text-button" onClick={onRetry}>
          Try again
        </button>
      )}
    </div>
  );
}
