// Ported from Seerr (MIT) — src/components/Common/LoadingSpinner/index.tsx. See NOTICES.md.

interface SpinnerProps {
  className?: string;
}

const SpinnerSvg = ({ className = "h-16 w-16" }: SpinnerProps) => (
  <svg
    className={className}
    viewBox="0 0 38 38"
    xmlns="http://www.w3.org/2000/svg"
    stroke="currentColor"
    aria-hidden="true"
  >
    <g fill="none" fillRule="evenodd">
      <g transform="translate(1 1)" strokeWidth="2">
        <circle strokeOpacity=".5" cx="18" cy="18" r="18" />
        <path d="M36 18c0-9.94-8.06-18-18-18">
          <animateTransform
            attributeName="transform"
            type="rotate"
            from="0 18 18"
            to="360 18 18"
            dur="1s"
            repeatCount="indefinite"
          />
        </path>
      </g>
    </g>
  </svg>
);

export function LoadingSpinner() {
  return (
    <div className="flex h-64 items-center justify-center text-accent">
      <SpinnerSvg className="h-16 w-16" />
    </div>
  );
}

export function SmallLoadingSpinner() {
  return (
    <div className="flex h-full w-full items-center justify-center text-accent">
      <SpinnerSvg className="h-10 w-10" />
    </div>
  );
}
