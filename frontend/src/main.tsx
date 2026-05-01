import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createBrowserRouter } from "react-router-dom";
import { router } from "@/App";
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

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={browserRouter} />
    </QueryClientProvider>
  </StrictMode>
);
