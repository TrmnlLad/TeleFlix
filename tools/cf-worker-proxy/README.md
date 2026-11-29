# TeleFlix CF Worker proxy

Forward proxy that routes outbound segment + m3u8 fetches through
Cloudflare's edge IPs. Solves the TLS-handshake-silent-drop problem
on netu.tv / cfglobalcdn (which IP-allowlists residential ISPs and
silently drops every other source IP).

CF Workers run on Cloudflare's `104.16.0.0/12` + `172.64.0.0/13`
ranges, which "anti-DMCA" CDNs trust implicitly because Cloudflare
is often *their* hosting provider — they can't blanket-block their
own infrastructure.

## One-time setup

```bash
# 1. Sign up at https://cloudflare.com (free)
# 2. Install wrangler (Cloudflare's deploy CLI)
npm install -g wrangler

# 3. Authenticate
wrangler login

# 4. Deploy this worker
cd tools/cf-worker-proxy
wrangler deploy
```

Wrangler prints the URL after deploy, something like:

```
https://teleflix-proxy.<your-cf-handle>.workers.dev
```

## Backend wiring

Set the URL in `backend/.env`:

```
TELEFLIX_CF_PROXY=https://teleflix-proxy.your-handle.workers.dev
```

Restart the backend. Done — the cuevana stream proxy + repelisplus
extractor will both transparently route IP-blocked CDN fetches
through the worker.

## What gets proxied

Only requests targeting hosts in `ALLOWED_HOSTS` (in `src/index.js`)
are forwarded. The allowlist covers every CDN the extractors have
observed; expanding it later is a one-line addition + `wrangler deploy`.

The proxy passes through Range headers, content-type, content-length,
and content-encoding — HLS players see a transparent passthrough.

## Cost

| Tier        | Requests / day | Cost   |
| ----------- | -------------- | ------ |
| Free        | 100,000        | $0     |
| Workers Paid| 10,000,000     | $5/mo  |

Per-playback ≈ 50 requests (master + variants + 30-ish segments + a
few retries). Free tier sustains ~2,000 plays/day.

## Logs

```bash
wrangler tail
```

Streams every request the worker handles — useful for debugging which
backend extractions are taking the proxy path.

## Safety

The allowlist prevents the worker from being abused as an open proxy.
Anyone calling it with `?u=` pointing at a non-listed host gets a 403.

If you want to invalidate the worker (rotate the URL, e.g. if the
public URL gets crawled by abuse scanners):

```bash
wrangler delete
wrangler deploy  # gets a new auto-generated subdomain
```
