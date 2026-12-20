# Deploying TeleFlix

The home server deploys `main` automatically. Nothing on GitHub can reach
into the server: the server pulls.

1. Open a PR. CI runs the `backend` (pytest) and `frontend` (typecheck +
   build) jobs.
2. Merge to `main`.
3. Within a minute, the server's deploy agent (`com.teleflix.deployer`,
   running `~/.teleflix-deploy/deployer.py`) sees the new commit. It deploys
   only if CI passed, the commit is a fast-forward of what the server runs,
   the server has no hand edits in progress, and the same checks pass again
   on the server.
4. Backend changes restart the backend, waiting up to 15 minutes for open
   streams to finish. Frontend changes hot-reload through the Vite dev server.
   A failed health check rolls back.

The outcome shows on the commit as the `deploy/production` status, and in
`/tmp/teleflix-deploy.log`.

| Control | Effect |
|---|---|
| `touch ~/.teleflix-deploy/PAUSED` | stop deploying (delete the file to resume) |
| `deployer.py --once --dry-run` | show what would happen |
| `deployer.py --retry` | retry the last failed commit |

`deployer.py` and the launchd plist here are copies for reference; the
server runs the ones in `~/.teleflix-deploy` and `~/Library/LaunchAgents`.
Never edit files in the server's checkout by hand; the agent waits until
those edits are gone.

## Public hostname (teleflix.kurtschrute.xyz)

Outside the LAN, TeleFlix is reached through the machine's existing Cloudflare
Tunnel and is gated by a **PIN** (`app/middleware/pin_gate.py`). Every request
that arrives through the tunnel needs a signed session cookie (30 days) from
`POST /auth/pin`; LAN requests never ask. Set `PUBLIC_PIN` in `backend/.env`
(with no PIN set, tunnel traffic is refused). Wrong guesses lock the IP after
5 tries for 15 min, and everyone after 20 failures in an hour. Changing the PIN
signs every device out. `/metrics` is never served publicly.

`PUBLIC_PIN_HASH` (default set in `backend/app/config.py`) takes precedence
over `PUBLIC_PIN`. It is a salted scrypt hash, so a forgotten PIN can be reset
by committing a new hash and letting the deploy agent ship it:

```
python3 -c "import hashlib,secrets,getpass;p=getpass.getpass('PIN: ');s=secrets.token_bytes(16);print(f'scrypt\$15\$8\$1\${len(p)}\${s.hex()}\${hashlib.scrypt(p.encode(),salt=s,n=2**15,r=8,p=1,maxmem=2**26,dklen=32).hex()}')"
```

Set `PUBLIC_PIN_HASH=` (empty) in `backend/.env` to go back to the plaintext PIN.

```
browser ──https──▶ Cloudflare ──▶ tunnel ──────── ──▶ 127.0.0.1:4175  com.teleflix.web
                                                   (vite preview: built bundle + API proxy)
LAN devices ──────────────────────────────────────▶ :5174           com.teleflix.frontend (dev server)
```

- `com.teleflix.web` (plist in this folder) serves `frontend/dist-public` on
  loopback only. The deploy agent rebuilds it on every frontend change
  (`deployer.py --build-public` does it by hand) and rolls it back on failure.
- Rewritten HLS URLs use the browser's origin. Behind the tunnel and the Vite
  proxy, `X-Forwarded-Proto` arrives as `https,http`, so the backend takes the
  first hop (`public_origin` in `app/api/cuevana_stream_proxy.py`).
- Tunnel ingress lives in `~/.cloudflared/config.yml`, which is shared with
  Audra. Adding a hostname needs a tunnel restart (a few seconds of downtime
  for both apps).

## Windows GPU box

`scripts/windows/deploy-agent.ps1` does the same job for the RTX 5070 PC. A
scheduled task ("TeleFlix Deploy", every minute while signed in) fetches main with
a read-only deploy key (remote `deploy`, so the interactive `origin` login is
untouched) and fast-forwards. When backend, frontend or compose files changed it
rebuilds the running stack (`docker compose up -d --build`, same override files as
what's running), and rolls back if `/healthz` fails. It waits up to 30 min for
active transcode sessions to finish first. A commit that failed is not retried.
State and log: `%USERPROFILE%\.teleflix-deploy` (`PAUSED` file pauses it).
