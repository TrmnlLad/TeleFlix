# TeleFlix

A personal, multi-platform streaming app for your home network.

- **Live TV** — watches IPTV channels from your own Xtream-Codes provider, with a Netflix-style channel rail (region/category filtering, EPG "now playing" data, multi-account slot pool so two TVs don't fight over one stream).
- **Movies & TV shows** — searches TMDB, embeds the player from a third-party source (VidFast.pro). Click-to-enable "ad-free" mode runs a stealth-patched Chromium scrape (`patchright`) that returns a direct m3u8 to the built-in player. Default playback is the embedded iframe (works everywhere, includes the source's ads). Ad-free is opt-in per movie.
- **Profiles** — a Netflix-style profile picker so different family members / TVs get their own state and (optionally) their own pinned IPTV account.
- **Runs anywhere** — Linux box, Mac, Raspberry Pi 4 with Android (LineageOS / KonstaKANG ATV) for a TV-friendly remote-control UI, or just open it in a browser on your phone.

You bring your own Xtream-Codes IPTV credentials and a free TMDB API key. TeleFlix is the player — it doesn't ship any content, channels, or accounts.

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
