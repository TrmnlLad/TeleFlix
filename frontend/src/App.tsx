import type { RouteObject } from "react-router-dom";
import { HomePage } from "@/routes/home-page";
import { TitleDetailPage } from "@/routes/title-detail-page";
import { WatchPage } from "@/routes/watch-page";
import { NotFoundPage } from "@/routes/not-found";
import { Layout } from "@/routes/layout";
import { LivePage } from "@/routes/live-page";
import { MoviesPage } from "@/routes/movies-page";
import { TvPage } from "@/routes/tv-page";

export const router: RouteObject[] = [
  {
    path: "/",
    element: <Layout />,
    children: [
      { index: true, element: <HomePage /> },
      { path: "movies", element: <MoviesPage /> },
      { path: "tv", element: <TvPage /> },
      { path: "title/movie/:tmdbId", element: <TitleDetailPage type="movie" /> },
      { path: "title/tv/:tmdbId", element: <TitleDetailPage type="series" /> },
      { path: "watch/movie/:tmdbId", element: <WatchPage type="movie" /> },
      { path: "watch/tv/:tmdbId/:season/:episode", element: <WatchPage type="series" /> },
      { path: "live", element: <LivePage /> },
      { path: "live/watch/:streamId", element: <LivePage /> },
      { path: "*", element: <NotFoundPage /> },
    ],
  },
];
