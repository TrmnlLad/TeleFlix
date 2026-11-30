import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createBrowserRouter } from "react-router-dom";
import { router } from "@/App";
import { ErrorBoundary } from "@/components/error-boundary";
import { PinGate } from "@/components/pin-gate";
import { installIosViewportFix } from "@/lib/ios-viewport-fix";
import "@/index.css";

// One-shot install of the iOS Safari pinch-zoom sticky recovery hook.
// No-op on browsers without the Visual Viewport API.
installIosViewportFix();

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 60_000,
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
});

const browserRouter = createBrowserRouter(router);

const rootEl = document.getElementById("root");
if (!rootEl) {
  document.body.innerHTML =
    '<div style="display:flex;align-items:center;justify-content:center;height:100vh;background:#0f0f0f;color:#fff;font-family:sans-serif;font-size:18px">Loading...</div>';
} else {
  createRoot(rootEl).render(
    <StrictMode>
      <ErrorBoundary>
        <QueryClientProvider client={queryClient}>
          <PinGate>
            <RouterProvider router={browserRouter} />
          </PinGate>
        </QueryClientProvider>
      </ErrorBoundary>
    </StrictMode>,
  );
}
