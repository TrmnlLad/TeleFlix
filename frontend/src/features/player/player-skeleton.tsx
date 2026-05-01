import { LoadingSpinner } from "@/components/loading-spinner";

export function PlayerSkeleton() {
  return (
    <div className="absolute inset-0 flex items-center justify-center bg-bg">
      <LoadingSpinner />
    </div>
  );
}
