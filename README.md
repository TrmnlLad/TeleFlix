# TeleFlix

A personal, multi-platform streaming app for your home network.

- **Live TV** — watches IPTV channels from your own Xtream-Codes provider, with a Netflix-style channel rail (region/category filtering, EPG "now playing" data, multi-account slot pool so two TVs don't fight over one stream).
- **Movies & TV shows** — searches TMDB, embeds the player from a third-party source (VidFast.pro). Click-to-enable "ad-free" mode runs a stealth headless-Chrome scrape that returns a direct m3u8 to the built-in player. Default playback is the embedded iframe (works everywhere, includes the source's ads). Ad-free is opt-in per movie.
- **Profiles** — a Netflix-style profile picker so different family members / TVs get their own state and (optionally) their own pinned IPTV account.
- **Runs anywhere** — Linux box, Mac, Raspberry Pi 4 with Android (LineageOS / KonstaKANG ATV) for a TV-friendly remote-control UI, or just open it in a browser on your phone.

You bring your own Xtream-Codes IPTV credentials and a free TMDB API key. TeleFlix is the player — it doesn't ship any content, channels, or accounts.

## Screenshot

> _(Add screenshots here once deployed.)_

## What you need

| | |
|---|---|
| **Python** | 3.12 |
| **Node** | 20+ |
| **pnpm** | 9+ (install with `npm i -g pnpm`) |
| **uv** | latest (Python package manager — install with `curl -LsSf https://astral.sh/uv/install.sh \| sh`) |
| **TMDB API token** | Free at <https://www.themoviedb.org/settings/api> → "API Read Access Token" |
| **Xtream-Codes provider** | _Optional._ Required only if you want the Live TV section. The app's movies/TV-show side works without one. |
| **Google Chrome** | _Optional._ Only the **ad-free** movie path needs it (see [About ad-free movie playback](#about-ad-free-movie-playback)). Default iframe playback and Live TV don't. |
| **Java 21 + Android SDK** | _Optional._ Only needed if you want to build the Android APK for a TV / phone. |

## Quickstart (local dev, ~5 minutes)

```bash
git clone <your-repo> teleflix
cd teleflix

cp backend/.env.example backend/.env       # then edit — see "Configuration" below
cp frontend/.env.example frontend/.env     # then edit

make install                               # installs backend + frontend deps
make dev                                   # runs both, Ctrl-C stops both
```

Then open <http://localhost:5173>:

- You'll land on the profile picker. Pick "Default" (or create one).
- The Home page shows trending movies & TV.
- Click any movie → "Watch Now" → you'll see the embedded player (iframe). The "Enable ad-free" button on that page triggers the Chrome-based extractor; see [About ad-free movie playback](#about-ad-free-movie-playback) for what it needs.
- If you set up IPTV in `backend/.env`, the **Live** tab shows your channel rail.

If something doesn't work, jump to [Troubleshooting](#troubleshooting).

## Configuration

### Backend — `backend/.env`

The minimum to start is `TMDB_API_KEY`. IPTV is opt-in and off by default. Every variable is documented inline in [`backend/.env.example`](./backend/.env.example).

| Variable | Required | What it is |
|---|---|---|
| `TMDB_API_KEY` | **Yes** | Your TMDB v4 read access token. |
| `CORS_ALLOWED_ORIGINS` | Yes (defaulted) | Origins the frontend is served from. Add your Pi's LAN URL here when deploying. |
| `IPTV_ENABLED` | No | `false` by default. Set `true` to enable Live TV. |
| `IPTV_HOSTS` | If IPTV on | Comma-separated provider hosts (e.g. `http://line.example.tv:80`). |
| `IPTV_USERNAME` / `IPTV_PASSWORD` | If IPTV on | Your provider login. (Or use `IPTV_ACCOUNTS` for multiple.) |
| `IPTV_ACCOUNTS` | No | JSON list of accounts for slot-pool playback (two TVs, two accounts). |
| `IPTV_PROFILES` | No | JSON list of TV/household profiles, optionally pinned to specific accounts. |
| `REDIS_URL` | No | Empty = in-process cache (fine for a Pi). Set if you run Redis. |

### Frontend — `frontend/.env`

| Variable | Required | What it is |
|---|---|---|
| `VITE_API_BASE` | Yes | Backend URL. `http://localhost:8001` for local dev; `http://<pi-lan-ip>:8001` for LAN deploy. |
| `VITE_TMDB_TOKEN` | Yes | Same TMDB token your backend uses. |

## About ad-free movie playback

Movies and TV shows have **two** playback modes:

1. **Iframe (default)** — embeds the source's player page. Works everywhere with no extra dependencies. Includes the source's pre-roll ads.
2. **Ad-free** — opt-in via a button on the watch page. The backend launches a stealth-patched Chrome (`patchright`), navigates the source page, captures the underlying m3u8, and feeds it to the built-in `hls.js` player. Adds ~30–75s on cache miss; cached for 30 min after.

### Requirements for ad-free mode

The backend host (the machine running `uvicorn`) needs:

- **Google Chrome** installed (the actual `Google Chrome` package, not Chromium — the extractor pins to `channel: "chrome"`). Install:
  - macOS: download from <https://www.google.com/chrome/>
  - Debian/Ubuntu: `wget -qO- https://dl.google.com/linux/linux_signing_key.pub | sudo apt-key add - && sudo sh -c 'echo "deb [arch=amd64] http://dl.google.com/linux/chrome/deb/ stable main" >> /etc/apt/sources.list.d/google-chrome.list' && sudo apt update && sudo apt install -y google-chrome-stable`
  - Raspberry Pi (ARM): Google Chrome doesn't ship for ARM Linux. Either run the backend on an x86 box, run it on a Pi with a desktop and use Chromium-as-Chrome via a symlink (untested; iframe playback always works as a fallback), or just leave ad-free disabled.
- **A graphical display.** The extractor runs in `headless=False` mode on purpose (Cloudflare blocks headless even with stealth patches). On a desktop OS this is fine. On a headless Linux server, install `xvfb` and prefix the backend command with `xvfb-run -a`. See the systemd unit example below.
- **Don't have your daily-driver Chrome already running** with a profile that fights for the same user-data-dir. The extractor uses its own profile dir under `$TMPDIR`, but Chrome 116+ sometimes forwards new launches to an existing session. If extraction logs show `Opening in existing browser session`, close your other Chrome windows or set `PATCHRIGHT_PROFILE_DIR` to a path well outside Chrome's known dirs.

### To disable ad-free entirely

If you don't want any of the above, set `EXTRACTION_ENABLED=false` in `backend/.env`. The `patchright` package will still install (it's a Python dep), but the browser is never launched. Movies still play via the default iframe.

After install, run this one-time step to download the stealth assets `patchright` ships with:

```bash
cd backend && uv run patchright install chromium
```

(This is harmless even if you only use system Chrome — `patchright` ships some assets it needs at runtime.)

## Deploying on a home server (Pi 4, mini-PC, anything Linux)

Tested target: Raspberry Pi 4 with Raspberry Pi OS / Ubuntu Server / Debian. The same steps work on any Linux box.

### 1. Install prerequisites

```bash
sudo apt update
sudo apt install -y python3.12 python3.12-venv git curl
curl -LsSf https://astral.sh/uv/install.sh | sh
curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
sudo apt install -y nodejs
sudo npm i -g pnpm
```

### 2. Clone and configure

```bash
git clone <your-repo> ~/teleflix
cd ~/teleflix

cp backend/.env.example backend/.env
cp frontend/.env.example frontend/.env

# Find this machine's LAN IP (the one your TVs/phones will use):
hostname -I | awk '{print $1}'
# e.g. 192.168.1.10
```

Edit `backend/.env`:

- Fill in `TMDB_API_KEY`.
- Add the LAN URL to `CORS_ALLOWED_ORIGINS`, e.g.
  `CORS_ALLOWED_ORIGINS=http://localhost:5173,http://192.168.1.10:5173,http://localhost,https://localhost,capacitor://localhost`
- If you want Live TV, set `IPTV_ENABLED=true` and fill in `IPTV_HOSTS` / `IPTV_USERNAME` / `IPTV_PASSWORD`.

Edit `frontend/.env`:

- Set `VITE_API_BASE=http://192.168.1.10:8001` (your LAN IP).
- Fill in `VITE_TMDB_TOKEN`.

### 3. Install + build

```bash
make install
make build              # produces frontend/dist/

# Optional — only if you want ad-free movie mode AND your machine has
# Chrome installed + a graphical display (or xvfb). See the
# "About ad-free movie playback" section above for the full constraints.
cd backend && uv run patchright install chromium && cd ..
```

### 4. Run the backend as a service

Create `/etc/systemd/system/teleflix.service` (replace `pi` with your username and the path with where you cloned):

```ini
[Unit]
Description=TeleFlix backend
After=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/teleflix/backend
EnvironmentFile=/home/pi/teleflix/backend/.env
ExecStart=/home/pi/.local/bin/uv run uvicorn app.main:app --host 0.0.0.0 --port 8001
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

> **Headless server + ad-free mode:** if you set `EXTRACTION_ENABLED=true` on a server with no display, install xvfb (`sudo apt install -y xvfb`) and prefix the `ExecStart` line with `/usr/bin/xvfb-run -a` so the windowed Chrome has a virtual display to attach to. If your Pi is ARM-only and can't install Google Chrome, leave `EXTRACTION_ENABLED=false` (the default) — iframe playback still works.

Then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now teleflix
sudo systemctl status teleflix          # should be "active (running)"
journalctl -u teleflix -f               # tail logs
```

### 5. Serve the frontend

The simplest option: serve the built `dist/` folder with `vite preview` as a second systemd unit.

Create `/etc/systemd/system/teleflix-web.service`:

```ini
[Unit]
Description=TeleFlix web UI
After=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/teleflix/frontend
ExecStart=/usr/bin/pnpm preview --host 0.0.0.0 --port 5173
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now teleflix-web
```

(Alternative: serve `frontend/dist/` with nginx if you want a real reverse proxy. Out of scope here — `vite preview` is enough for a home LAN.)

### 6. Open the firewall

```bash
sudo ufw allow 8001/tcp
sudo ufw allow 5173/tcp
```

(Skip if `ufw` isn't installed / running.)

### 7. Visit it from another device

From a phone or laptop on the same Wi-Fi: `http://192.168.1.10:5173`.

## Building the Android APK (optional)

For Android TV / Android phone use. Requires Java 21 and the Android SDK command-line tools.

```bash
# Install Java 21 (macOS):
brew install openjdk@21
# or on Linux:
sudo apt install -y openjdk-21-jdk

# Install Android SDK command-line tools:
# https://developer.android.com/studio#command-line-tools-only
# After unzipping, accept licenses:
sdkmanager --licenses

# Make sure the frontend .env points at the LAN IP, not localhost,
# because the APK runs on a different device:
echo "VITE_API_BASE=http://192.168.1.10:8001" > frontend/.env
echo "VITE_TMDB_TOKEN=<your-token>" >> frontend/.env

# Build:
make build-apk

# The debug APK lands at:
#   frontend/android/app/build/outputs/apk/debug/app-debug.apk
```

Sideload it onto your Android device:

```bash
adb install -r frontend/android/app/build/outputs/apk/debug/app-debug.apk
```

If your backend is on a non-localhost LAN IP, you also need to whitelist that IP for cleartext HTTP in `frontend/android/app/src/main/res/xml/network_security_config.xml` — there's a comment explaining where to add it.

### Optional: rebrand the APK

The default appId is `us.chato.teleflix`. To change it (if you publish your own fork):

1. Pick a reverse-DNS id you control, e.g. `com.example.myteleflix`.
2. Edit `frontend/capacitor.config.ts` → `appId`.
3. Move the Kotlin source dir `frontend/android/app/src/main/java/us/chato/teleflix/` to your new package path and update each file's `package …` line.
4. Update `frontend/android/app/build.gradle` `namespace` and `applicationId`.
5. Update `<string name="package_name">` and `<string name="custom_url_scheme">` in `frontend/android/app/src/main/res/values/strings.xml`.
6. Update the `ACTION_STOP` constant in `IptvPlayerActivity.kt`.

## Updating

```bash
cd ~/teleflix
git pull
make install
make build
sudo systemctl restart teleflix teleflix-web
```

## Troubleshooting

**Profile picker won't load / I see a network error on first page load.**
Your frontend can't reach the backend. Check `VITE_API_BASE` in `frontend/.env` is the right URL, and that you can `curl http://localhost:8001/healthz` from the same machine.

**Live TV channels don't load (works for movies though).**
IPTV isn't enabled or the credentials are wrong. Check `IPTV_ENABLED=true`, `IPTV_HOSTS=…`, and that the username/password log into your provider's normal portal too. The backend logs (`journalctl -u teleflix -f`) will tell you specifically what failed.

**"Slot busy" banner when starting Live TV.**
You only have one IPTV account configured and another device is already streaming. Either stop the other stream, or configure a second account via `IPTV_ACCOUNTS` so each TV gets its own slot.

**APK shows a blank white screen.**
Almost always `VITE_API_BASE` was wrong at APK-build time (e.g. set to `localhost`, which on the phone means the phone itself, not your Pi). Set it to your Pi's LAN IP, rebuild the APK with `make build-apk`, reinstall.

**Backend won't start: "database is locked" or migration error.**
Stop any other backend instance, then `rm backend/.cache/teleflix-profiles.sqlite*` to start clean. Migrations will replay on next launch.

**`make dev` says port 5173 (or 8001) is in use.**
Something else is bound. `lsof -i :5173` to find it. Either stop it, or change the port in `frontend/vite.config.ts` (frontend) or pass `--port` to `uvicorn` in `backend/Makefile` (backend).

**`make install` fails on the backend with a Playwright/Patchright error.**
The ad-free movie extractor uses a stealth-patched browser. After install, run `cd backend && uv run patchright install chromium` to download its assets.

**Ad-free mode hangs / errors with `Opening in existing browser session` or `TargetClosedError`.**
You have a regular Chrome window open with a profile that's blocking patchright from launching its own. Quit Chrome (or all profiles of it), then retry. If that's not workable for you, set `EXTRACTION_ENABLED=false` in `backend/.env` and use the default iframe playback.

**Ad-free mode errors with `BrowserType.launch_persistent_context: Browser closed unexpectedly` on a Pi or headless server.**
The extractor opens a visible Chrome window — there's no display attached. Either (a) install `xvfb` and prefix the backend with `xvfb-run -a` (see the systemd note in the Pi deploy section), or (b) leave `EXTRACTION_ENABLED=false` and use iframe playback.

**Ad-free mode errors with `Executable doesn't exist at /…/Google Chrome`.**
Google Chrome isn't installed on the host running the backend. Install it (see [About ad-free movie playback](#about-ad-free-movie-playback)) or set `EXTRACTION_ENABLED=false`.

## Legal

This is a personal-use tool. **You** are responsible for the IPTV provider credentials you configure and for the legality of accessing third-party media sources in your jurisdiction. TeleFlix ships no content, no channels, and no accounts. Do not redistribute.

## License

[MIT](./LICENSE).
