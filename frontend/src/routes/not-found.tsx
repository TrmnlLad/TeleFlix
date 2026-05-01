import { Link } from "react-router-dom";

export function NotFoundPage() {
  return (
    <div className="py-24 text-center">
      <h1 className="text-3xl font-bold text-text-1">404</h1>
      <p className="mt-2 text-text-3">That page doesn't exist.</p>
      <Link
        to="/"
        className="mt-6 inline-block rounded-md bg-accent px-4 py-2 text-sm font-medium text-white hover:bg-accent-hover"
      >
        Back home
      </Link>
    </div>
  );
}
