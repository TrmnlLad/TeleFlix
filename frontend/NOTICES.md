# Third-Party Notices

This project incorporates code from open-source projects. Their licenses are preserved
alongside the original copyright notices.

## Seerr — MIT License

<https://github.com/seerr-team/seerr> (commit on `develop` branch as of 2026-04-26)

The following files in this repository are derived from Seerr. Where listed, files have
been modified — unrelated dependencies (auth, i18n, request workflow, server APIs) were
removed and the data layer was rewritten to point at TeleFlix's own backend and TMDB.

| TeleFlix file | Seerr source |
|---|---|
| `tailwind.config.ts` | `tailwind.config.js` (theme tokens only) |
| `src/components/loading-spinner.tsx` | `src/components/Common/LoadingSpinner/index.tsx` |
| `src/components/title-card-skeleton.tsx` | `src/components/TitleCard/Placeholder.tsx` |
| `src/components/title-card.tsx` | `src/components/TitleCard/index.tsx` (heavily simplified — watchlist/blocklist/request/i18n removed) |
| `src/features/title/series-hero.tsx` | `src/components/TvDetails/index.tsx` (lines 1–250, hero only — request/manage/blocklist/ratings/i18n removed) |
| `src/features/title/season-episodes.tsx` | `src/components/TvDetails/Season/index.tsx` (data source switched from Seerr to TMDB direct; CachedImage → plain img; i18n removed; "Watch" CTA added) |

Seerr's full license is reproduced below.

```
MIT License

Copyright (c) Seerr

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
