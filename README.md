# TeleFlix

A self-hosted streaming platform for the home network (live TV, movies and shows on web, phones and an Android TV app) with an **NVIDIA GPU transcoding pipeline** that can run on a remote GPU worker.

![TeleFlix home](docs/screenshots/home.jpg)

## Highlights

- **Zero-copy GPU transcoding.** Streams are re-encoded entirely on the GPU (NVDEC → `scale_cuda` → NVENC, frames never leave VRAM) into an adaptive 1080p / 720p / 480p HLS ladder.
- **Measured, not claimed.** The built-in benchmark ramps concurrent real-time streams per encoder. On an RTX 5070, `h264_nvenc` sustained **12 concurrent 1080p60 → 720p streams vs. 9 on a Ryzen 7 8700F (libx264)**, and at 9 streams host CPU fell from **77% to 13% (−83%)**.
- **Distributed GPU worker.** A controller with no NVIDIA GPU (a Mac) hands sessions to a remote RTX 5070 worker over a token-authenticated REST API, relays its HLS output, and falls back to local encoding when the worker is unreachable.
- **Custom player.** hls.js player with a seek bar that shows the GPU-encoded, buffered and played ranges, quality switching, keyboard shortcuts, and a live stats panel (pipeline, encode speed, how far ahead the GPU is).
- **Observability.** Prometheus metrics and a provisioned Grafana dashboard: GPU / NVENC / NVDEC utilization, VRAM, power, per-session fps and speed.
- **Ships itself.** GitHub Actions CI (220+ backend tests, type check, build, Docker smoke test) and pull-based deploy agents on macOS and Windows that verify, deploy, health-check and roll back.
- **Public access, gated.** Exposed through Cloudflare Tunnel behind a server-side PIN gate with HMAC-signed sessions and brute-force lockout; LAN use stays frictionless.

![GPU Lab: CPU vs. GPU side by side, live load and benchmark](docs/screenshots/gpu-lab.jpg)

## Architecture

```mermaid
flowchart LR
  subgraph Clients
    B[Browser / phone]
    TV[Android TV app<br/>Capacitor]
  end

  CF[Cloudflare Tunnel<br/>+ PIN gate]

  subgraph Controller["Controller (macOS)"]
    WEB[React + Vite<br/>static bundle, API proxy]
    API[FastAPI backend]
    TM[Transcode manager<br/>sessions, reaper, telemetry]
    DB[(SQLite<br/>profiles)]
    PROM[Prometheus /metrics]
  end

  subgraph Worker["GPU worker (Windows, Docker + WSL2)"]
    WAPI[FastAPI worker API<br/>X-Teleflix-Worker-Token]
    FF["FFmpeg<br/>NVDEC → scale_cuda → NVENC"]
    GPU[(RTX 5070)]
  end

  SRC[Live TV / VOD sources]
  GRAF[Grafana]

  B & TV -->|HTTPS| CF --> WEB --> API
  API --> DB
  API --> TM
  TM -->|"local encode<br/>(VideoToolbox / CPU)"| TM
  TM -->|"create session<br/>relay HLS"| WAPI --> FF --> GPU
  FF -->|pull source| API
  API --> SRC
  PROM --> GRAF
  API --- PROM
```

## Tech stack

| Layer | Tools |
|---|---|
| Frontend | React, TypeScript, Vite, Tailwind CSS, TanStack Query, hls.js, Capacitor (Android TV) |
| Backend | Python, FastAPI, Pydantic, SQLAlchemy + Alembic, SQLite, httpx, structlog |
| Media / GPU | FFmpeg (jellyfin-ffmpeg), NVIDIA NVENC / NVDEC, CUDA filters, HLS ABR |
| Infra | Docker Compose (GPU passthrough), Nginx, Prometheus, Grafana, GitHub Actions, Cloudflare Tunnel |
| Testing | pytest (220+ tests), TypeScript, Docker smoke test |

TeleFlix doesn't ship any content, channels or accounts: you bring your own IPTV provider and a TMDB API key.

## What you need

| | |
|---|---|
| **Python** | 3.12 |
| **Node** | 20+ |
| **pnpm** | 9+ (install with `npm i -g pnpm`) |
| **uv** | latest (Python package manager — install with `curl -LsSf https://astral.sh/uv/install.sh \| sh`) |
| **TMDB API token** | Free at <https://www.themoviedb.org/settings/api> → "API Read Access Token" |
| **Xtream-Codes provider** | _Optional._ Required only if you want the Live TV section. The app's movies/TV-show side works without one. |
| **Java 21 + Android SDK** | _Optional._ Only needed if you want to build the Android APK for a TV / phone. |

## Run with Docker (recommended)

Everything (API, web app, ffmpeg with NVENC) in two containers. The first
visit asks you to create and name a profile; nothing else to set up.

```bash
cp .env.example .env        # put your free TMDB token in TMDB_API_KEY
make up                     # = docker compose up -d --build
# → http://localhost:8080
```

| Command | What it runs |
|---|---|
| `make up` | Web (nginx) + backend, CPU transcoding |
| `make up-gpu` | Same, with the NVIDIA GPU: NVDEC → `scale_cuda` → NVENC |
| `make up-worker` | GPU + lends it to another TeleFlix on the LAN |
| `make observability` | Adds Prometheus + Grafana (http://localhost:3000) |
| `make doctor` | Which encoders really work inside the container |
| `make bench` | CPU vs GPU live-transcode benchmark |

**Windows + NVIDIA** (Docker Desktop, WSL2 backend, current driver):

```powershell
.\scripts\windows\teleflix.ps1 doctor      # driver, Docker, GPU-in-container check
.\scripts\windows\teleflix.ps1 up-gpu      # → http://localhost:8080
```

```mermaid
flowchart LR
  B[Browser / TV / phone] -->|:8080| W[web: nginx + SPA]
  W -->|/profiles /iptv /transcode ...| A[backend: FastAPI]
  A --> F[ffmpeg: NVDEC → scale_cuda → NVENC]
  A -->|/metrics| P[Prometheus] --> G[Grafana]
  A -. GPU sessions over LAN .-> R[remote GPU worker]
  A --- D[(volume /data: profiles, EPG, benchmarks)]
```

Data lives in the `teleflix-data` volume; a local video folder
(`TELEFLIX_MEDIA_DIR`, default `./media`) is mounted read-only for the GPU Lab.

## GPU Lab: NVENC transcoding, measured

`/lab` in the app. It re-encodes a live source, either a generated 1080p60
test pattern, a file from your media library, or a stream URL, into HLS
(single rendition or a 1080/720/480 ABR ladder; H.264, HEVC or AV1) and plays
it, with the hardware's numbers next to the picture.

- **Zero-copy GPU pipeline.** NVDEC decodes into CUDA frames, `scale_cuda`
  resizes them in VRAM, NVENC encodes. Raw frames never cross PCIe; an ABR
  ladder is one decode and three encodes.
- **Capability probing, not guessing.** Each encoder gets a real 15-frame
  test encode (and NVENC the CUDA filter path), so "compiled in but no GPU
  in the container" is caught. Falls back NVENC → VideoToolbox → CPU, and
  from GPU decode to CPU decode + `hwupload_cuda` when NVDEC rejects a source.
- **CPU vs GPU, side by side.** One click starts the same source on both and
  shows fps, speed vs real time and per-process CPU (psutil) for each.
- **Telemetry.** GPU / NVENC / NVDEC utilisation, VRAM, temperature and power
  from `nvidia-smi`; per-session fps/speed/CPU; exported at `/metrics` and
  charted in the bundled Grafana dashboard.
- **Session management.** Concurrency cap (GeForce allows 8 NVENC sessions),
  idle reaping, path-confined media access, an SSRF allowlist for URLs.

### Benchmark

```bash
make bench                                    # in the backend container
.\scripts\windows\teleflix.ps1 bench-native    # bare-metal Windows (ffmpeg + Python)
```

For each encoder (CPU libx264 and every working GPU encoder) it ramps
N = 1, 2, 3, … concurrent live transcodes of a 1080p60 H.264 source (played
in real time, looped) to 720p HLS. A step passes when every stream keeps
≥ 0.97x real time. It records host CPU, ffmpeg CPU, GPU, NVENC, NVDEC, VRAM
and power at every step, and stops at the first failure or at the driver's
NVENC session limit. The report (`latest.md`, `.json`, `.svg`) leads with a
sentence like *"On an RTX 5070, h264_nvenc sustained N concurrent real-time
1080p60 → 720p transcodes vs M on the CPU; at M streams host CPU fell from
X% to Y%."* The GPU Lab shows the latest one.

### Borrow a GPU over the LAN

A TeleFlix without an NVIDIA GPU (say a Mac mini) can send GPU sessions to
one that has it (say a Windows PC with an RTX card):

```powershell
# on the GPU machine
.\scripts\windows\teleflix.ps1 worker -Controller <controller-ip>
```

It prints the lines to add to the controller's `.env`
(`TRANSCODE_REMOTE_WORKER`, `TRANSCODE_REMOTE_TOKEN`, ...). The controller
then creates GPU sessions on the worker, authenticated with the shared
token, and relays the HLS back, so players only ever talk to one server. In
the GPU Lab both machines appear, and **CPU vs GPU** runs the CPU half on the
controller and the GPU half on the worker.

## Quickstart (local dev, ~5 minutes)

> **Goal of this quickstart:** prove the app runs on your machine. Just localhost. Don't worry about LAN access, your Pi, your phone, or the APK yet — those have their own sections further down. Get the green light here first.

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
- The Home page shows trending movies & TV from TMDB.
- Click any movie → "Watch Now" → the iframe player loads. The "Enable ad-free" button on that page triggers the patchright extractor; see [About ad-free movie playback](#about-ad-free-movie-playback) for what it needs.
- If you set up IPTV in `backend/.env`, the **Live** tab shows your channel rail.

If something doesn't work, jump to [Troubleshooting](#troubleshooting).

Once this works, you can move on to [LAN access from phones / TVs](#deploying-on-a-home-server-pi-4-mini-pc-anything-linux) or [Building the Android APK](#building-the-android-apk-optional). Both are layered on top of this same setup — you don't redo anything.

## Configuration

### Backend — `backend/.env`

The minimum to start is `TMDB_API_KEY`. IPTV is opt-in and off by default. Every variable is documented inline in [`backend/.env.example`](./backend/.env.example).

| Variable | Required | What it is |
|---|---|---|
| `TMDB_API_KEY` | **Yes** | Your TMDB v4 read access token. |
| `CORS_ALLOWED_ORIGINS` | Yes (defaulted) | Origins the frontend is served from. Add your Pi's LAN URL here when deploying. |
| `IPTV_ENABLED` | No | `false` by default. Set `true` to enable Live TV. |
| `IPTV_HOSTS` | If IPTV on | The "DNS" / "Premium DNS" hostnames your IPTV provider gave you, comma-separated, **with the `http://` prefix kept exactly as the provider listed them**. Most Xtream-Codes providers serve plain HTTP. Multiple hosts are mirrors — TeleFlix fails over between them automatically. |
| `IPTV_USERNAME` / `IPTV_PASSWORD` | If IPTV on | Your provider login (the same creds you'd put into a Smarters / OTT app). Or use `IPTV_ACCOUNTS` if you have more than one login. |

> **If you received these credentials from the repo owner directly**, the provider info card maps to env vars like this:
>
> ```env
> IPTV_HOSTS=http://candycloudtrex.fyi,http://candycloudtrex.men,http://candytrex.fyi
> IPTV_USERNAME=<paste the Username from the card>
> IPTV_PASSWORD=<paste the Password from the card>
> ```
>
> The fourth line on the card — `Smarters: http://mag.marsweb.co` — is the portal URL for legacy IPTV apps (Smarters, TiviMate, etc.). **Don't** put it in `IPTV_HOSTS` or anywhere else here; TeleFlix doesn't use that portal. The three Premium DNS hosts above are the only ones the backend needs.
| `IPTV_ACCOUNTS` | No | JSON list of accounts for slot-pool playback (two TVs, two accounts). |
| `IPTV_PROFILES` | No | JSON list of TV/household profiles, optionally pinned to specific accounts. |
| `REDIS_URL` | No | Empty = in-process cache (fine for a Pi). Set if you run Redis. |

### Frontend — `frontend/.env`

| Variable | Required | What it is |
|---|---|---|
| `VITE_API_BASE` | Yes | Backend URL. `http://localhost:8001` for local dev; `http://<pi-lan-ip>:8001` for LAN deploy. |
| `VITE_TMDB_TOKEN` | Yes | Same TMDB token your backend uses. |

### Network access (firewall + DNS allowlists)

On a default home network nothing here matters — just skip ahead. Read this section if you run a deep firewall (pfSense, OPNsense, EdgeRouter with strict outbound rules) or an upstream DNS filter (Pi-hole, AdGuard Home, NextDNS with custom blocklists). The host running the backend needs **outbound** access to:

| Destination | Why | Port / scheme |
|---|---|---|
| `api.themoviedb.org`, `image.tmdb.org` | Movie/TV metadata + posters | HTTPS 443 |
| `vidfast.pro` (and the CDNs it serves) | Movie/TV iframe + ad-free extraction | HTTPS 443 |
| Your IPTV provider's "Premium DNS" hostnames (the ones you put in `IPTV_HOSTS`) | Live TV channel list, EPG data, video segments | **HTTP** 80 (or whatever port your provider URL specifies) |
| The hosts in `IPTV_IMAGE_PROXY_ALLOWED_HOSTS` | Channel logos in the rail | HTTP/HTTPS, varies by provider |

**Two practical things that bite people:**

- **Plain HTTP egress matters for IPTV.** Your provider's Premium DNS URLs are `http://`, not `https://`. If you've configured your firewall to block outbound port 80 (or to MITM/inspect HTTP and break it), Live TV will hang on the channel list with no useful error. The fix is to add explicit allow rules in pfSense (or whatever) for those exact hostnames on TCP/80. Same in reverse: if you log outbound traffic and see hangs, check `journalctl -u teleflix -f` for `ConnectTimeout`/`ReadTimeout` against your provider host — that's the signal.
- **DNS blocklists sometimes flag IPTV provider domains.** Lists like Steven Black's "fakenews + gambling + pirated" or NextDNS's "potentially harmful domains" occasionally drop legitimate IPTV provider hostnames. If your DNS layer blocks them, the backend logs `getaddrinfo failed` and the channel list won't load. Whitelist them in Pi-hole / AdGuard Home / NextDNS.

If the credentials shared with you point at the owner's specific provider, the exact hostnames to allowlist (firewall + DNS) are:

```
candycloudtrex.fyi
candycloudtrex.men
candytrex.fyi
```

All three on TCP/80 (plain HTTP). For pfSense: a single alias holding all three FQDNs and a LAN→WAN allow rule on TCP/80 to that alias is the cleanest setup.

If you only care about movies/TV and leave IPTV off, only the TMDB + VidFast rows matter.

## About ad-free movie playback

Movies and TV shows have **two** playback modes:

1. **Iframe (default)** — embeds the source's player page. Works everywhere with no extra dependencies. Includes the source's pre-roll ads.
2. **Ad-free** — opt-in via a button on the watch page. The backend launches `patchright` (a stealth-patched Chromium fork), navigates the source page, captures the underlying m3u8, and feeds it to the built-in `hls.js` player. Adds ~30–75s on cache miss; cached for 30 min after.

### Setup for ad-free mode

`patchright` is already a Python dependency, so `make install` pulls it in. After install, run this one-time step to download the stealth-patched Chromium binary it uses:

```bash
cd backend && uv run patchright install chromium
```

That's it for the package side. You do **not** need to install Google Chrome — patchright ships its own bundled Chromium and uses that.

The one runtime caveat:

- **A graphical display is required.** The extractor runs in `headless=False` on purpose (Cloudflare blocks headless even with stealth patches). On a desktop OS this is fine. On a headless Linux server (e.g. a Pi without a desktop), install `xvfb` and prefix the backend command with `xvfb-run -a` so the windowed Chromium has a virtual display to attach to. The systemd example below shows where.

### To disable ad-free entirely

If you don't want extraction at all (e.g. you're on a tiny ARM box and can't run a graphical browser), set `EXTRACTION_ENABLED=false` in `backend/.env`. Movies still play via the default iframe — only the opt-in "Ad-free" button is a no-op.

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

# Optional — only if you want ad-free movie mode. Downloads the
# stealth-patched Chromium that patchright uses (~300 MB).
# Also needs a graphical display at runtime (or xvfb on a headless server).
# See the "About ad-free movie playback" section above.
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

> **Headless server + ad-free mode:** if you set `EXTRACTION_ENABLED=true` on a server with no display, install xvfb (`sudo apt install -y xvfb`) and prefix the `ExecStart` line with `/usr/bin/xvfb-run -a` so the windowed Chromium has a virtual display to attach to. If you don't care about ad-free, leave `EXTRACTION_ENABLED=false` (the default) — iframe playback still works without any browser.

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

## Installing as a PWA on iPhone (optional)

If you don't want to deal with the Android APK or you're on iOS, you can install TeleFlix as a Progressive Web App from your phone's browser. It launches without Safari chrome, has its own home-screen icon, and respects the iPhone safe-area inset (status bar + Dynamic Island don't overlap the nav).

**One-time:**

1. Make sure the backend is running and the frontend is reachable on your LAN — i.e. `make dev` going on the host machine, and you can hit `http://<host-lan-ip>:5173` from the phone's Wi-Fi.
2. On the iPhone, open **Safari** (must be Safari, not Chrome — only Safari supports Add to Home Screen on iOS).
3. Browse to `http://<host-lan-ip>:5173`.
4. Tap the **Share** button (square with the up arrow), scroll down, tap **Add to Home Screen**.
5. Confirm. The TeleFlix icon appears on your home screen.

Tap the icon. The app launches full-bleed: no URL bar, no Safari tabs, no status-bar bleed-through. Pull down with two fingers to reveal Safari's swipe-down sheet if you need to copy the URL out.

This works the same on Android Chrome (look for "Install app" or the install icon in the address bar). On desktop Chrome / Edge there's an install button in the URL bar too.

**No service worker, no offline mode.** This is a "Tier 1" install — the app still requires the backend to be reachable on your LAN to do anything. If you walk out of Wi-Fi range, it stops working until you're back. That's deliberate; full offline mode would need a service worker, more wiring, and gives nothing useful for a media app whose content is on your home network anyway.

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
Your frontend can't reach the backend. Check `VITE_API_BASE` in `frontend/.env` is the right URL, and that you can `curl http://localhost:8001/healthz` from the same machine. **Diagnostic shortcut:** if you're hitting it from a phone on the LAN, open `http://<host-lan-ip>:8001/healthz` directly in the phone's browser. If it returns `{"status":"ok"}`, the backend is reachable and the issue is inside the page (CORS or `VITE_API_BASE`). If it hangs or errors, the issue is below the page (firewall, Wi-Fi isolation, backend not bound to 0.0.0.0).

**Phone or TV can't reach the LAN URL at all (page never loads, even though it works on the Mac).**
Three usual suspects:
1. **macOS Application Firewall** is blocking `node` and/or `python3` from accepting incoming connections. Open **System Settings → Network → Firewall → Options** and either turn Stealth Mode off, or explicitly allow `node` and `python3.12` to receive incoming connections. (Linux servers: `sudo ufw allow 8001/tcp` and `sudo ufw allow 5173/tcp`, or whatever firewall you run.)
2. **Router AP/client isolation** — many routers, especially on a "guest" SSID, prevent devices on the same Wi-Fi from talking to each other. Make sure the phone is on the **same SSID** as the host machine (not a separate guest network), and check your router admin for an "AP isolation" / "client isolation" setting and turn it OFF for your main SSID.
3. The host machine isn't bound to `0.0.0.0`. The backend already binds via `--host 0.0.0.0` in the Makefile, and Vite via `host: "0.0.0.0"` in `vite.config.ts` — both are correct out of the box. If you've changed those, restore them.

**The Mac (or laptop) running the backend goes to sleep and the app stops mid-show.**
You're running on a laptop that sleeps when the lid closes. Two fixes: (a) keep it awake while you watch — macOS: `caffeinate -d &` in a terminal, or System Settings → Battery → Options → Prevent automatic sleeping when display is off; Linux: `systemd-inhibit --what=idle:sleep:shutdown sleep infinity` or set `HandleLidSwitch=ignore` in `/etc/systemd/logind.conf`. (b) Move the deployment to an always-on machine — a Pi, mini-PC, or any spare box. The [Pi deploy section](#deploying-on-a-home-server-pi-4-mini-pc-anything-linux) covers this and is what most people end up doing once they've used the app a few times.

**Live TV channels don't load (works for movies though).**
IPTV isn't enabled or the credentials are wrong. Check `IPTV_ENABLED=true`, `IPTV_HOSTS=…`, and that the username/password log into your provider's normal portal too. The backend logs (`journalctl -u teleflix -f`) will tell you specifically what failed.

**Live TV channel rail spins forever / "categories failed to load" / `ReadTimeout` in the backend logs.**
The backend can't reach your provider's hosts. From the host running the backend, try `curl -I http://candycloudtrex.fyi` (or whichever hostname is first in your `IPTV_HOSTS`). If it hangs or fails, your firewall or DNS layer is blocking outbound HTTP to that hostname. See [Network access](#network-access-firewall--dns-allowlists). pfSense + strict-outbound users almost always need to add a hostname allow rule on TCP/80.

**Movies fail to load metadata / "Failed to resolve title" / TMDB errors in the logs.**
The backend can't reach TMDB. Check outbound HTTPS to `api.themoviedb.org` is allowed. If you run a strict DNS allowlist, whitelist `*.themoviedb.org` and `*.tmdb.org`.

**Channel logos in the rail are blank / 403 in the browser network tab.**
Either the logo's host isn't in `IPTV_IMAGE_PROXY_ALLOWED_HOSTS` (open `backend/.env`, add the host shown in the failed image URL), or the backend's outbound to that host is firewall-blocked. Default list works for most providers; expand if logos for specific channels stay blank.

**"Slot busy" banner when starting Live TV.**
You only have one IPTV account configured and another device is already streaming. Either stop the other stream, or configure a second account via `IPTV_ACCOUNTS` so each TV gets its own slot.

**APK shows a blank white screen.**
Almost always `VITE_API_BASE` was wrong at APK-build time (e.g. set to `localhost`, which on the phone means the phone itself, not your Pi). Set it to your Pi's LAN IP, rebuild the APK with `make build-apk`, reinstall.

**Backend won't start: "database is locked" or migration error.**
Stop any other backend instance, then `rm backend/.cache/teleflix-profiles.sqlite*` to start clean. Migrations will replay on next launch.

**`make dev` says port 5173 (or 8001) is in use.**
Something else is bound. `lsof -i :5173` to find it. Either stop it, or change the port in `frontend/vite.config.ts` (frontend) or pass `--port` to `uvicorn` in `backend/Makefile` (backend).

**Ad-free mode errors with `Executable doesn't exist` or similar browser-not-found error.**
You haven't downloaded patchright's bundled Chromium yet. Run `cd backend && uv run patchright install chromium`.

**Ad-free mode errors with `BrowserType.launch_persistent_context: Browser closed unexpectedly` on a Pi or headless server.**
The extractor opens a visible Chromium window — there's no display attached. Either (a) install `xvfb` and prefix the backend with `xvfb-run -a` (see the systemd note in the Pi deploy section), or (b) leave `EXTRACTION_ENABLED=false` and use iframe playback.

**Ad-free mode hangs or `TargetClosedError`.**
Usually a transient Cloudflare challenge or a browser crash. Retry; if it persists, restart the backend so the persistent Chromium profile is recreated. As a fallback, set `EXTRACTION_ENABLED=false` and use iframe playback.

## Legal

This is a personal-use tool. **You** are responsible for the IPTV provider credentials you configure and for the legality of accessing third-party media sources in your jurisdiction. TeleFlix ships no content, no channels, and no accounts. Do not redistribute.

## License

[MIT](./LICENSE).

## Deploying

Merges to `main` deploy to the home server automatically once CI passes. See [deploy/README.md](deploy/README.md).
