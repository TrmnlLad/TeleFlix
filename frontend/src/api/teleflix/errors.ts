// Error code enum — must stay aligned with backend `app/errors.py` and
// scraper-spec.md §11. The backend's `code` field is authoritative.

export type ErrorCode =
  | "VALIDATION_ERROR"
  | "TITLE_NOT_FOUND"
  | "AMBIGUOUS_TITLE"
  | "EPISODE_NOT_FOUND"
  | "UPSTREAM_BLOCKED"
  | "EXTRACTION_FAILED"
  | "STREAM_UNAVAILABLE"
  | "UPSTREAM_TIMEOUT"
  | "RATE_LIMITED"
  | "CONFIGURATION_ERROR"
  | "NOT_FOUND"
  | "METHOD_NOT_ALLOWED"
  | "INTERNAL_ERROR"
  | string; // tolerate forward-compat codes

export interface ErrorBody {
  code: ErrorCode;
  message: string;
  details?: Record<string, unknown> | null;
  request_id: string;
}

export interface ErrorEnvelope {
  error: ErrorBody;
}

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly code: ErrorCode,
    public readonly body: ErrorBody | null,
    message: string
  ) {
    super(message);
    this.name = "ApiError";
  }

  static fromResponse(response: Response, raw: unknown): ApiError {
    const envelope = raw as Partial<ErrorEnvelope> | undefined;
    const body = envelope?.error ?? null;
    const code = body?.code ?? `HTTP_${response.status}`;
    const message = body?.message ?? response.statusText ?? "Request failed";
    return new ApiError(response.status, code, body, message);
  }

  get retryable(): boolean {
    return RETRYABLE_CODES.has(this.code);
  }

  get requestId(): string | undefined {
    return this.body?.request_id;
  }
}

const RETRYABLE_CODES = new Set<ErrorCode>([
  "UPSTREAM_TIMEOUT",
  "UPSTREAM_BLOCKED",
  "EXTRACTION_FAILED",
  "RATE_LIMITED",
]);

export interface ErrorUx {
  variant: "form" | "empty" | "warning" | "chooser";
  cta: "fix-input" | "search-again" | "pick-one" | "back-to-series" | "retry" | "wait-and-retry" | "try-another";
}

// Maps every error code to a UI variant + CTA. The <ErrorState> component reads this.
export const ERROR_UX: Record<string, ErrorUx> = {
  VALIDATION_ERROR: { variant: "form", cta: "fix-input" },
  TITLE_NOT_FOUND: { variant: "empty", cta: "search-again" },
  AMBIGUOUS_TITLE: { variant: "chooser", cta: "pick-one" },
  EPISODE_NOT_FOUND: { variant: "empty", cta: "back-to-series" },
  UPSTREAM_BLOCKED: { variant: "warning", cta: "retry" },
  STREAM_UNAVAILABLE: { variant: "empty", cta: "try-another" },
  UPSTREAM_TIMEOUT: { variant: "warning", cta: "retry" },
  RATE_LIMITED: { variant: "warning", cta: "wait-and-retry" },
  EXTRACTION_FAILED: { variant: "warning", cta: "retry" },
  CONFIGURATION_ERROR: { variant: "warning", cta: "retry" },
};

export function uxFor(code: ErrorCode): ErrorUx {
  return ERROR_UX[code] ?? { variant: "warning", cta: "retry" };
}
