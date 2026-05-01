import { ExclamationTriangleIcon, MagnifyingGlassIcon } from "@heroicons/react/24/outline";
import { ApiError, uxFor, type ErrorCode } from "@/api/teleflix/errors";

interface Props {
  error: unknown;
  onRetry?: () => void;
}

export function ErrorState({ error, onRetry }: Props) {
  const { code, message, requestId } = describe(error);
  const ux = uxFor(code);

  const Icon = ux.variant === "empty" ? MagnifyingGlassIcon : ExclamationTriangleIcon;

  return (
    <div className="flex flex-col items-center justify-center gap-3 py-16 text-center">
      <Icon className="h-12 w-12 text-text-4" />
      <div className="text-lg font-semibold text-text-1">{titleFor(code)}</div>
      <div className="max-w-md text-sm text-text-3">{message}</div>
      {onRetry && ux.variant !== "empty" && (
        <button
          onClick={onRetry}
          className="mt-2 rounded-md bg-accent px-4 py-2 text-sm font-medium text-white hover:bg-accent-hover"
        >
          {ux.cta === "wait-and-retry" ? "Try again in a moment" : "Try again"}
        </button>
      )}
      {requestId && (
        <div className="mt-2 text-xs text-text-4">request_id: {requestId}</div>
      )}
    </div>
  );
}

function describe(error: unknown): { code: ErrorCode; message: string; requestId?: string } {
  if (error instanceof ApiError) {
    return { code: error.code, message: error.message, requestId: error.requestId };
  }
  if (error instanceof Error) {
    return { code: "INTERNAL_ERROR", message: error.message };
  }
  return { code: "INTERNAL_ERROR", message: "Something went wrong." };
}

function titleFor(code: ErrorCode): string {
  switch (code) {
    case "TITLE_NOT_FOUND":
      return "No matches";
    case "EPISODE_NOT_FOUND":
      return "Episode not found";
    case "AMBIGUOUS_TITLE":
      return "Multiple matches";
    case "UPSTREAM_BLOCKED":
      return "Source temporarily unavailable";
    case "STREAM_UNAVAILABLE":
      return "Not available on this source";
    case "UPSTREAM_TIMEOUT":
      return "Took too long";
    case "RATE_LIMITED":
      return "Slow down a moment";
    case "VALIDATION_ERROR":
      return "Invalid input";
    case "CONFIGURATION_ERROR":
      return "Configuration error";
    case "IPTV_CHANNEL_MISSING":
      return "This channel isn't available";
    case "IPTV_UNAVAILABLE":
    case "IPTV_ALL_HOSTS_DOWN":
      return "IPTV provider unreachable";
    default:
      return "Something went wrong";
  }
}
