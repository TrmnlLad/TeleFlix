import { ExclamationTriangleIcon } from "@heroicons/react/24/outline";

interface Props {
  onRetry: () => void;
  streamUrl: string;
}

export function PlayerFallback({ onRetry, streamUrl }: Props) {
  return (
    <div
      className="flex w-full flex-col items-center justify-center gap-4 bg-black p-8 text-center"
      style={{ aspectRatio: "16 / 9" }}
    >
      <ExclamationTriangleIcon className="h-12 w-12 text-amber-400" />
      <div className="text-lg font-semibold text-gray-100">Player didn't load</div>
      <p className="max-w-md text-sm text-gray-400">
        VidFast didn't initialize within a few seconds. This usually means the source isn't
        available, or the upstream is temporarily blocked.
      </p>
      <div className="flex gap-3">
        <button
          onClick={onRetry}
          className="rounded-md bg-indigo-600 px-4 py-2 text-sm font-medium text-white hover:bg-indigo-500"
        >
          Try again
        </button>
        <a
          href={streamUrl}
          target="_blank"
          rel="noreferrer"
          className="rounded-md border border-gray-700 px-4 py-2 text-sm font-medium text-gray-200 hover:border-gray-500"
        >
          Open in new tab
        </a>
      </div>
    </div>
  );
}
