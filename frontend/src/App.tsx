import type { RouteObject } from "react-router-dom";
import { HomePage } from "@/routes/home-page";
import { TitleDetailPage } from "@/routes/title-detail-page";
import { WatchPage } from "@/routes/watch-page";
import { NotFoundPage } from "@/routes/not-found";
import { Layout } from "@/routes/layout";
import { LivePage } from "@/routes/live-page";
import { MoviesPage } from "@/routes/movies-page";
import { TvPage } from "@/routes/tv-page";
import { CuevanaListPage } from "@/routes/cuevana-list-page";
import { CuevanaDetailPage } from "@/routes/cuevana-detail-page";
import { CuevanaWatchPage } from "@/routes/cuevana-watch-page";
import { LabPage } from "@/routes/lab-page";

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
      { path: "lab", element: <LabPage /> },
      // Cuevana (Spanish VOD)
      { path: "peliculas", element: <CuevanaListPage type="movie" /> },
      { path: "series-es", element: <CuevanaListPage type="series" /> },
      { path: "cuevana/movie/:postId", element: <CuevanaDetailPage type="movie" /> },
      { path: "cuevana/series/:postId", element: <CuevanaDetailPage type="series" /> },
      { path: "watch/cuevana/movie/:postId", element: <CuevanaWatchPage type="movie" /> },
      { path: "watch/cuevana/series/:postId", element: <CuevanaWatchPage type="series" /> },
      { path: "watch/cuevana/series/:postId/:season/:episode", element: <CuevanaWatchPage type="series" /> },
      { path: "*", element: <NotFoundPage /> },
    ],
  },
];
